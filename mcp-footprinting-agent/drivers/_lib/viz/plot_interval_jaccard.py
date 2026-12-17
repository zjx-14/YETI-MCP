#!/usr/bin/env python3
"""Interval-Jaccard squares in the Supplementary Fig. 32 / 33 style.

Each matrix is one subplot. Matrices passed in one call share a colour scale:
0 to the 98th percentile of their off-diagonal values. The diagonal is 1 and
is left blank. Rows are reordered by average linkage of 1 − Jaccard.

Names are 5 pt. One layer names every row when a 5 pt label fits. Otherwise
two layers name every row, which is the 107-cell-type square. A class table
draws the strip and the key. Pass both the cell-type matrix and the region
matrix to share the scale used by Supplementary Figs. 32 and 33.

The matrix TSV has names in the first row and the first column. A class TSV
has ``cell_type`` or ``name``, ``class``, and an optional ``class_color``.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path


FIG_W = 180.0
LABEL_PT = 5.0
LABEL_PITCH_PT = 7.4
NAME_W = 11.4
LAYER_GAP = 1.6
TEXT_PAD = 0.5
STRIP = 2.0
STRIP_GAP = 0.4
BOTTOM = 1.0
TOP = 6.0
TITLE_H = 4.0
LEGEND_H = 22.0
CBAR_W = 1.55
CBAR_H = 17.7
INK = "#1A1A1A"
TEXT = "#2B2D42"
UNASSIGNED = "#BDBDBD"

_KNOWN_COLOR = {
    "GLUT": "#cb6751",
    "GABA": "#3191ed",
    "GABA+Dopa": "#08519C",
    "NonN": "#da8dc9",
    "Unassigned": UNASSIGNED,
    "CTX": "#4C78A8",
    "HIP": "#E45756",
    "CN": "#F58518",
    "THM": "#B279A2",
    "MB": "#72B7B2",
    "CB": "#54A24B",
    "PN": "#FF9DA6",
}
_CYCLE = (
    "#0072B2", "#D55E00", "#009E73", "#CC79A7",
    "#E69F00", "#56B4E9", "#8C564B", "#F0E442",
)
_KNOWN_LABEL = {
    "CTX": "Cortex",
    "HIP": "Hippocampus",
    "CN": "Cerebral nuclei",
    "THM": "Thalamus",
    "MB": "Midbrain",
    "CB": "Cerebellum",
    "PN": "Pons",
}


def _inches(mm: float) -> float:
    return mm / 25.4


def _axes_rect(fig_w: float, fig_h: float, x: float, y: float, w: float, h: float) -> list[float]:
    return [x / fig_w, y / fig_h, w / fig_w, h / fig_h]


def read_matrix(path: str) -> tuple[list[str], list[list[float]]]:
    with Path(path).open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle, delimiter="\t"))
    if len(rows) < 2:
        raise ValueError(f"matrix is empty: {path}")
    names = rows[0][1:]
    body = rows[1:]
    if [row[0] for row in body] != names:
        raise ValueError(f"matrix row names do not match the header: {path}")
    matrix = []
    for row in body:
        if len(row) != len(names) + 1:
            raise ValueError(f"matrix is not square: {path}")
        matrix.append([float(value) for value in row[1:]])
    if len(matrix) != len(names):
        raise ValueError(f"matrix is not square: {path}")
    return names, matrix


def read_classes(path: str) -> dict[str, dict[str, str]]:
    with Path(path).open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle, delimiter="\t"))
    if not rows:
        raise ValueError(f"class table is empty: {path}")
    fields = {name.lower(): name for name in rows[0]}
    key_field = next((fields[name] for name in ("cell_type", "name", "region") if name in fields), None)
    class_field = next((fields[name] for name in ("class", "cell_class", "brain_structure") if name in fields), None)
    if key_field is None or class_field is None:
        raise ValueError(f"class table needs a name column and a class column: {path}")
    color_field = fields.get("class_color") or fields.get("color")
    label_field = fields.get("class_label") or fields.get("label")
    out: dict[str, dict[str, str]] = {}
    for row in rows:
        name = (row.get(key_field) or "").strip()
        if not name:
            continue
        out[name] = {
            "class": (row.get(class_field) or "").strip() or "Unassigned",
            "color": (row.get(color_field) or "").strip() if color_field else "",
            "label": (row.get(label_field) or "").strip() if label_field else "",
        }
    return out


def average_linkage_order(distance: list[list[float]]) -> list[int]:
    """Leaf order from average-linkage clustering of a symmetric distance."""
    n = len(distance)
    if n <= 1:
        return list(range(n))
    members: list[list[int]] = [[i] for i in range(n)]
    active = list(range(n))
    dist = [row[:] for row in distance]
    while len(active) > 1:
        best_i, best_j = active[0], active[1]
        best = dist[best_i][best_j]
        for left_i in range(len(active)):
            for right_i in range(left_i + 1, len(active)):
                left, right = active[left_i], active[right_i]
                if dist[left][right] < best:
                    best = dist[left][right]
                    best_i, best_j = left, right
        size_i, size_j = len(members[best_i]), len(members[best_j])
        members[best_i] = members[best_i] + members[best_j]
        for other in active:
            if other in (best_i, best_j):
                continue
            merged = (size_i * dist[best_i][other] + size_j * dist[best_j][other]) / (size_i + size_j)
            dist[best_i][other] = dist[other][best_i] = merged
        active.remove(best_j)
    return members[active[0]]


def cluster(names: list[str], matrix: list[list[float]]) -> tuple[list[str], list[list[float]]]:
    n = len(names)
    distance = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            value = min(1.0, max(0.0, 1.0 - matrix[i][j]))
            distance[i][j] = distance[j][i] = value
    order = average_linkage_order(distance)
    labels = [names[i] for i in order]
    ordered = [[matrix[i][j] for j in order] for i in order]
    return labels, ordered


def off_diagonal(matrix: list[list[float]]) -> list[float]:
    values = []
    for i in range(len(matrix)):
        for j in range(i + 1, len(matrix)):
            values.append(matrix[i][j])
    return values


def percentile(values: list[float], prob: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    index = prob / 100.0 * (len(ordered) - 1)
    lo = int(math.floor(index))
    hi = int(math.ceil(index))
    if lo == hi:
        return ordered[lo]
    frac = index - lo
    return ordered[lo] * (1.0 - frac) + ordered[hi] * frac


def shared_vmax(matrices: list[list[list[float]]]) -> float:
    values: list[float] = []
    for matrix in matrices:
        values.extend(off_diagonal(matrix))
    return max(0.05, percentile(values, 98))


def layout_for(layers: int) -> dict[str, float]:
    left = 3.0 if layers == 1 else 1.8
    right = 3.0 if layers == 1 else 2.0
    curve = 4.5 if layers == 1 else 3.2
    ylab = 21.0 if layers == 1 else NAME_W + LAYER_GAP + NAME_W + TEXT_PAD + curve
    heat = FIG_W - left - ylab - STRIP_GAP - STRIP - right
    if heat <= 0:
        raise ValueError("the label gutter does not fit on a 180 mm canvas")
    fig_h = BOTTOM + LEGEND_H + ylab + heat + TITLE_H + TOP
    return {
        "left": left, "right": right, "curve": curve, "ylab": ylab,
        "xlab": ylab, "heat": heat, "fig_h": fig_h,
    }


def choose_layers(n: int, requested: str) -> int:
    if requested in {"1", "2"}:
        return int(requested)
    if requested != "auto":
        raise ValueError("layers must be auto, 1, or 2")
    heat = layout_for(1)["heat"]
    if n <= 1:
        return 1
    row_pt = (heat / 25.4 * 72.0) / n
    return 1 if row_pt >= LABEL_PITCH_PT else 2


def named_rows(n: int, heat_mm: float, layers: int) -> list[int]:
    if layers == 2 or n <= 1:
        return list(range(n))
    row_pt = (heat_mm / 25.4 * 72.0) / n
    step = max(1, int(math.ceil(LABEL_PITCH_PT / row_pt)))
    if step == 1:
        return list(range(n))
    n_slots = int(math.ceil(n / step))
    edges = [int(round(i * n / n_slots)) for i in range(n_slots + 1)]
    chosen = []
    for start, stop in zip(edges[:-1], edges[1:]):
        if stop > start:
            chosen.append((start + stop - 1) // 2)
    return chosen


def _write_matrix(path: Path, labels: list[str], matrix: list[list[float]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t")
        writer.writerow(["name", *labels])
        for name, row in zip(labels, matrix):
            writer.writerow([name, *[f"{value:.6f}" for value in row]])


def _palette(labels: list[str], groups: dict[str, str], colors: dict[str, str]) -> dict[str, str]:
    palette: dict[str, str] = {}
    for name in labels:
        group = groups[name]
        if group in palette:
            continue
        if colors.get(group):
            palette[group] = colors[group]
        elif group in _KNOWN_COLOR:
            palette[group] = _KNOWN_COLOR[group]
        else:
            palette[group] = _CYCLE[len(palette) % len(_CYCLE)]
    return palette


def _curve(fig, x0: float, y0: float, x1: float, y1: float, *, horizontal: bool) -> None:
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path as MplPath
    if horizontal:
        span = x1 - x0
        points = [(x0, y0), (x0 + 0.55 * span, y0), (x1 - 0.45 * span, y1), (x1, y1)]
    else:
        span = y1 - y0
        points = [(x0, y0), (x0, y0 + 0.55 * span), (x1, y1 - 0.45 * span), (x1, y1)]
    path = MplPath(points, [MplPath.MOVETO, MplPath.CURVE4, MplPath.CURVE4, MplPath.CURVE4])
    fig.add_artist(PathPatch(path, facecolor="none", edgecolor=INK, lw=0.4, clip_on=False, zorder=5))


def _draw(stem: Path, title: str, labels: list[str], matrix: list[list[float]],
          groups: dict[str, str], given_colors: dict[str, str], given_labels: dict[str, str],
          vmax: float, layers: int) -> dict:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.cm import ScalarMappable
    from matplotlib.colors import Normalize
    from matplotlib.patches import Rectangle

    box = layout_for(layers)
    heat = box["heat"]
    fig_h = box["fig_h"]
    heat_y = BOTTOM + LEGEND_H + box["xlab"]
    fig = plt.figure(figsize=(_inches(FIG_W), _inches(fig_h)), facecolor="white")
    ax = fig.add_axes(_axes_rect(
        FIG_W, fig_h, box["left"] + box["ylab"], heat_y, heat, heat,
    ))
    n = len(labels)
    cmap = plt.get_cmap("viridis")
    norm = Normalize(vmin=0.0, vmax=vmax, clip=True)
    for row in range(n):
        for col in range(n):
            face = "white" if row == col else cmap(float(norm(matrix[row][col])))
            ax.add_patch(Rectangle((col - 0.5, row - 0.5), 1, 1, facecolor=face, edgecolor="none", lw=0))
    ax.set_xlim(-0.5, n - 0.5)
    ax.set_ylim(n - 0.5, -0.5)
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_color(INK)
        spine.set_linewidth(0.4)
    ax.set_aspect("equal")

    palette = _palette(labels, groups, given_colors)
    chosen = named_rows(n, heat, layers)
    heat_left = box["left"] + box["ylab"]
    outer_shift = TEXT_PAD + NAME_W + LAYER_GAP
    inner_curve = 1.8 if layers == 2 else box["curve"]
    for index in chosen:
        outer = layers == 2 and index % 2 == 1
        y_mm = heat_y + heat - (index + 0.5) / n * heat
        x_name = heat_left - inner_curve - (outer_shift if outer else 0.0)
        _curve(fig, x_name / FIG_W, y_mm / fig_h, heat_left / FIG_W, y_mm / fig_h, horizontal=True)
        fig.text(
            (x_name - (0.3 if outer else 0.6)) / FIG_W, y_mm / fig_h, labels[index],
            fontsize=LABEL_PT, fontfamily="Helvetica", color=TEXT,
            ha="right", va="center", clip_on=False, zorder=6,
        )
        x_mm = heat_left + (index + 0.5) / n * heat
        y_name = heat_y - inner_curve - (outer_shift if outer else 0.0)
        _curve(fig, x_mm / FIG_W, heat_y / fig_h, x_mm / FIG_W, y_name / fig_h, horizontal=False)
        fig.text(
            x_mm / FIG_W, (y_name - (0.3 if outer else 0.0)) / fig_h, labels[index],
            fontsize=LABEL_PT, fontfamily="Helvetica", color=TEXT,
            ha="center", va="top", rotation=90, clip_on=False, zorder=6,
        )

    strip = fig.add_axes(_axes_rect(
        FIG_W, fig_h, heat_left + heat + STRIP_GAP, heat_y, STRIP, heat,
    ))
    strip.set_xlim(0, 1)
    strip.set_ylim(n - 0.5, -0.5)
    for index, name in enumerate(labels):
        strip.add_patch(Rectangle((0, index - 0.5), 1, 1, facecolor=palette[groups[name]], edgecolor="none"))
    strip.set_xticks([])
    strip.set_yticks([])
    for spine in strip.spines.values():
        spine.set_visible(False)

    fig.text(
        (heat_left + heat / 2) / FIG_W, (heat_y + heat + TITLE_H - 0.3) / fig_h, title,
        fontsize=LABEL_PT, fontfamily="Helvetica", color=INK, ha="center", va="top",
    )
    order = []
    for name in labels:
        group = groups[name]
        if group not in order:
            order.append(group)
    cursor = box["left"] + box["ylab"]
    key_y = BOTTOM + LEGEND_H - 4.2
    fig.text(cursor / FIG_W, (key_y + 4.2) / fig_h, "Class", fontsize=LABEL_PT,
             fontfamily="Helvetica", color=INK, ha="left", va="top")
    right = cursor
    for group in order:
        label = given_labels.get(group) or _KNOWN_LABEL.get(group) or group
        fig.patches.append(Rectangle(
            (cursor / FIG_W, (key_y - 1.1) / fig_h), 2.2 / FIG_W, 2.1 / fig_h,
            transform=fig.transFigure, facecolor=palette[group], edgecolor="none", clip_on=False,
        ))
        fig.text((cursor + 2.8) / FIG_W, key_y / fig_h, label, fontsize=LABEL_PT,
                 fontfamily="Helvetica", color=TEXT, ha="left", va="center")
        cursor += 2.8 + max(8.0, 1.6 * len(label))
        right = cursor
    bar_ax = fig.add_axes(_axes_rect(FIG_W, fig_h, right + 4.0, BOTTOM + (LEGEND_H - CBAR_H) / 2, CBAR_W, CBAR_H))
    bar = fig.colorbar(ScalarMappable(norm=norm, cmap=cmap), cax=bar_ax)
    bar.outline.set_linewidth(0.4)
    bar.outline.set_edgecolor(INK)
    step = 0.2 if vmax > 0.55 else 0.1
    ticks = [0.0]
    cursor_tick = step
    while cursor_tick < vmax - 0.03:
        ticks.append(round(cursor_tick, 2))
        cursor_tick += step
    if vmax - ticks[-1] > 0.02:
        ticks.append(round(float(vmax), 2))
    bar.set_ticks(ticks)
    bar.ax.set_yticklabels(
        ["0" if not tick else (rf"$\geq${tick:.2f}" if tick == ticks[-1] else f"{tick:.2f}") for tick in ticks],
        fontsize=LABEL_PT, color=TEXT,
    )
    bar.set_label("Interval Jaccard", fontsize=LABEL_PT, color=TEXT, rotation=270, va="bottom")
    stem.parent.mkdir(parents=True, exist_ok=True)
    for ext in (".pdf", ".svg", ".png"):
        fig.savefig(stem.with_suffix(ext), facecolor="white")
    plt.close(fig)
    return {"layers": layers, "named": len(chosen), "n": n}


def plot(matrices: list[tuple[str, str]], classes: dict[str, str], outdir: str,
         name: str = "interval_jaccard", layers: str = "auto") -> dict:
    if not matrices:
        raise ValueError("give at least one LABEL=path matrix")
    loaded = []
    for label, path in matrices:
        names, matrix = read_matrix(path)
        labels, ordered = cluster(names, matrix)
        class_path = classes.get(label, "")
        groups = {item: "Unassigned" for item in labels}
        given_colors: dict[str, str] = {}
        given_labels: dict[str, str] = {}
        if class_path:
            table = read_classes(class_path)
            missing = [item for item in labels if item not in table]
            if missing:
                raise ValueError(f"{label} has no class for {', '.join(missing[:8])}")
            for item in labels:
                groups[item] = table[item]["class"]
                if table[item]["color"]:
                    given_colors[table[item]["class"]] = table[item]["color"]
                if table[item]["label"]:
                    given_labels[table[item]["class"]] = table[item]["label"]
        loaded.append((label, labels, ordered, groups, given_colors, given_labels))
    vmax = shared_vmax([matrix for _label, _names, matrix, _g, _c, _t in loaded])
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "colour_scale.tsv").write_text(f"vmin\tvmax\n0\t{vmax:.6f}\n", encoding="utf-8")
    figures: list[str] = []
    panels = []
    safe = name if name else "interval_jaccard"
    for label, labels, ordered, groups, given_colors, given_labels in loaded:
        stem_name = safe if len(loaded) == 1 else f"{safe}_{label}"
        stem = out / stem_name
        _write_matrix(stem.with_name(stem_name + "_clustered.tsv"), labels, ordered)
        used = choose_layers(len(labels), layers)
        drawn = _draw(stem, label, labels, ordered, groups, given_colors, given_labels, vmax, used)
        figures.extend(str(stem.with_suffix(ext)) for ext in (".png", ".pdf", ".svg"))
        panels.append({"label": label, "layers": drawn["layers"], "named": drawn["named"], "n": drawn["n"]})
    return {
        "ok": True,
        "vmax": vmax,
        "vmin": 0.0,
        "panels": panels,
        "figures": figures,
        "tables": [str(out / "colour_scale.tsv")],
    }


def _split(spec: str) -> tuple[str, str]:
    text = spec.strip()
    if "=" not in text:
        raise ValueError(f"spec needs LABEL=path: {spec}")
    label, path = text.split("=", 1)
    label, path = label.strip(), path.strip()
    if not label or not path:
        raise ValueError(f"spec needs LABEL=path: {spec}")
    return label, path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", action="append", default=[], help="LABEL=path square Jaccard TSV")
    parser.add_argument("--class", dest="classes", action="append", default=[], help="LABEL=path class TSV")
    parser.add_argument("--layers", default="auto", choices=["auto", "1", "2"])
    parser.add_argument("--outdir", required=True)
    parser.add_argument("--name", default="interval_jaccard")
    args = parser.parse_args()
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    summary: dict = {"ok": False, "figures": []}
    try:
        matrices = [_split(spec) for spec in args.matrix]
        classes = dict(_split(spec) for spec in args.classes)
        summary.update(plot(matrices, classes, str(outdir), args.name, args.layers))
    except (ValueError, OSError) as exc:
        summary["error"] = str(exc)
    (outdir / "plot.json").write_text(json.dumps(summary, indent=2))
    return 0 if summary.get("ok") else 3


if __name__ == "__main__":
    raise SystemExit(main())
