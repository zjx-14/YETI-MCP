#!/usr/bin/env python3
"""Footprint-length ridge plots in the SF17 / SF18 / SF19 style.

``grid`` (SF17, SF18): one column per condition, one ridge per method.
Curves are max-normalized histograms of interval length (end − start),
smoothed with a 1 bp Gaussian. A black tick is the median when a call set
has at least 20 intervals. A blank row is a call set with no intervals.
Pass ``methods`` with one name to draw only that method.

``ranked`` (SF19): one method, ridges are groups (cell types, regions, or
the conditions of that method) ordered by footprint count. The baseline
segment is the interquartile range and the vertical tick is the median.
Optional class colors come from the table or a class TSV.

Inputs are a histogram TSV, BED files (``PANEL:RIDGE=path``), or both.
Histogram columns: ``length_bp`` and ``n``, plus ``panel`` / ``method`` for
a grid and ``name`` or ``cell_type`` for ranked groups.

Writes ``{outdir}/{name}.png``, ``.pdf``, ``.svg``, the histogram used, a
summary TSV, and ``plot.json``.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.ticker import FixedLocator, FuncFormatter, NullFormatter

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plot_theme as T

MM = 25.4
FIG_W = 180.0
INK = "#1D3557"
TEXT = "#2B2D42"
BASELINE = "#E6E8EB"
UNASSIGNED = "#9AA0A6"
PANEL_PT = 8.0

# Same caller order as Supplementary Fig. 17 / 18.
CANONICAL = (
    "Neph",
    "Wellington",
    "RGT-HINT",
    "DNase2TF",
    "Footprint-tools",
    "ACCESS-ATAC",
    "ChromBPNet",
    "scPrinter",
    "CENTIPEDE",
    "MILLIPEDE",
    "PIQ",
    "FLR",
    "BinDNase",
    "msCentipede",
    "TOBIAS",
)
EXTRA_COLORS = {"msCentipede": "#7B3FA0"}
CLASS_CYCLE = (
    "#0072B2", "#D55E00", "#009E73", "#CC79A7",
    "#E69F00", "#56B4E9", "#8C564B", "#7B3FA0",
)

LENGTH_COLS = ("length_bp", "length", "bp")
COUNT_COLS = ("n", "count")
PANEL_COLS = ("panel", "assay", "kind")
NAME_COLS = ("name", "cell_type", "region")
METHOD_COLS = ("method", "caller", "tool")
CLASS_COLS = ("class", "cell_class")
COLOR_COLS = ("class_color", "color")
TITLE_COLS = ("title", "label")

MIN_CURVE = 5
MIN_MEDIAN = 20


class Series:
    def __init__(self) -> None:
        self.counts: dict[int, int] = {}
        self.klass = ""
        self.color = ""
        self.title = ""

    def add(self, length: int, n: int, klass: str, color: str, title: str) -> None:
        if length > 0 and n > 0:
            self.counts[length] = self.counts.get(length, 0) + n
        if klass and not self.klass:
            self.klass = klass
        if color and not self.color:
            self.color = color
        if title and not self.title:
            self.title = title

    @property
    def n(self) -> int:
        return sum(self.counts.values())


def log(message: str) -> None:
    sys.stderr.write(f"[plot] {message}\n")


def _inches(mm: float) -> float:
    return mm / MM


def _apply_style() -> None:
    plt.rcParams.update({
        "font.family": "sans-serif",
        "font.sans-serif": ["Helvetica", "Arial", "DejaVu Sans"],
        "font.size": 6,
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
        "svg.fonttype": "none",
        "axes.unicode_minus": False,
        "figure.facecolor": "white",
        "savefig.facecolor": "white",
    })


def _axes_rect(fig_w: float, fig_h: float, x: float, y: float, w: float, h: float) -> list[float]:
    return [x / fig_w, y / fig_h, w / fig_w, h / fig_h]


def _pretty(name: str) -> str:
    text = name.replace("_", " ").strip()
    return text or name


def _open_text(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", newline="")
    return path.open(encoding="utf-8", newline="")


def _read_table(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    with _open_text(path) as handle:
        sample = handle.readline()
        if not sample.strip():
            return [], []
        delimiter = "\t" if "\t" in sample else ","
        handle.seek(0)
        reader = csv.DictReader(handle, delimiter=delimiter)
        rows = []
        for row in reader:
            if row is None:
                continue
            rows.append({(k or "").strip(): (v or "").strip() for k, v in row.items()})
        return list(reader.fieldnames or []), rows


def _field(row: dict[str, str], names: tuple[str, ...]) -> str:
    folded = {key.lower(): key for key in row}
    for name in names:
        key = folded.get(name.lower())
        if key and row[key].strip():
            return row[key].strip()
    return ""


def _as_int(text: str) -> int | None:
    try:
        return int(round(float(text)))
    except (TypeError, ValueError):
        return None


def _display_method(name: str) -> str:
    """Collapse HINT / RGT-HINT (and the other theme aliases) to one row label."""
    canon = T.normalize_method_name(name)
    for item in CANONICAL:
        if item == canon or T.normalize_method_name(item) == canon:
            return item
    return canon or name


def _match_method(name: str, wanted: str) -> bool:
    if name.lower() == wanted.lower():
        return True
    return T.normalize_method_name(name).lower() == T.normalize_method_name(wanted).lower()


def _keep_method(name: str, methods: list[str] | None) -> bool:
    if not methods:
        return True
    return any(_match_method(name, wanted) for wanted in methods)


def _method_color(name: str, index: int) -> str:
    extra = EXTRA_COLORS.get(name) or EXTRA_COLORS.get(T.normalize_method_name(name))
    known = T.method_color(name, default="")
    if known:
        return known
    if extra:
        return extra
    return CLASS_CYCLE[index % len(CLASS_CYCLE)]


def _smooth(values: np.ndarray, sigma: float) -> np.ndarray:
    if sigma <= 0 or values.size < 2:
        return values
    radius = max(int(round(3 * sigma)), 1)
    grid = np.arange(-radius, radius + 1, dtype=float)
    kernel = np.exp(-0.5 * (grid / sigma) ** 2)
    kernel /= kernel.sum()
    smoothed = np.convolve(values, kernel, mode="same")
    if smoothed.size == values.size:
        return smoothed
    start = (smoothed.size - values.size) // 2
    return smoothed[start:start + values.size]


def _quantile(counts: dict[int, int], prob: float) -> float | None:
    total = sum(counts.values())
    if total <= 0:
        return None
    need = prob * total
    acc = 0
    for length in sorted(counts):
        acc += counts[length]
        if acc >= need:
            return float(length)
    return None


def _curve(counts: dict[int, int], sigma: float) -> tuple[np.ndarray, np.ndarray] | None:
    if sum(counts.values()) < MIN_CURVE or not counts:
        return None
    hi = max(max(counts), 1) + int(round(3 * sigma)) + 1
    arr = np.zeros(hi + 1, dtype=float)
    for length, n in counts.items():
        if 0 < length <= hi:
            arr[length] = n
    smoothed = _smooth(arr, sigma)
    smoothed[:1] = 0.0
    peak = float(smoothed.max())
    if peak <= 0:
        return None
    xs = np.arange(1, hi + 1, dtype=float)
    return xs, smoothed[1:] / peak


def _hist_from_bed(path: Path) -> dict[int, int]:
    counts: dict[int, int] = {}
    with _open_text(path) as handle:
        for line in handle:
            if not line.strip() or line[0] in "#!" or line.startswith(("track", "browser")):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                parts = line.split()
            if len(parts) < 3:
                continue
            try:
                length = int(parts[2]) - int(parts[1])
            except ValueError:
                continue
            if length > 0:
                counts[length] = counts.get(length, 0) + 1
    return counts


def _split_spec(spec: str) -> tuple[str, str]:
    if "=" not in spec:
        return "", spec.strip()
    label, path = spec.rsplit("=", 1)
    return label.strip(), path.strip()


def _panel_and_ridge(label: str) -> tuple[str, str]:
    if ":" in label:
        panel, ridge = label.split(":", 1)
        return panel.strip() or "footprints", ridge.strip()
    return "footprints", label.strip()


def _load_classes(path: str | None) -> dict[str, tuple[str, str]]:
    if not path:
        return {}
    _header, rows = _read_table(Path(path))
    out: dict[str, tuple[str, str]] = {}
    if not rows:
        raise ValueError(f"class table has no rows: {path}")
    for row in rows:
        name = _field(row, ("cell_type", "name", "region"))
        klass = _field(row, CLASS_COLS)
        if name:
            out[name] = (klass, _field(row, COLOR_COLS))
    if not out:
        raise ValueError(
            f"class table needs a name column (cell_type, name, or region) and class: {path}"
        )
    return out


def _absorb_row(
    store: dict[tuple[str, str, str], Series],
    *,
    layout: str,
    default_panel: str,
    row: dict[str, str],
    methods: list[str] | None,
) -> None:
    length = _as_int(_field(row, LENGTH_COLS))
    count = _as_int(_field(row, COUNT_COLS))
    if length is None or count is None:
        return
    method = _field(row, METHOD_COLS)
    if method:
        method = _display_method(method)
    panel = _field(row, PANEL_COLS)
    name = _field(row, NAME_COLS)
    klass = _field(row, CLASS_COLS)
    color = _field(row, COLOR_COLS)
    title = _field(row, TITLE_COLS)
    if layout == "grid":
        figure = panel or name or default_panel or "footprints"
        if method:
            ridge = method
        elif methods and len(methods) == 1:
            ridge = _display_method(methods[0])
        else:
            ridge = "footprints"
        owner = ridge
    elif name:
        figure = panel or default_panel or "footprints"
        ridge = name
        owner = method
    elif panel and method:
        figure = default_panel or "footprints"
        ridge = panel
        owner = method
    else:
        figure = default_panel or panel or "footprints"
        ridge = panel or method or "footprints"
        owner = method
    if owner and not _keep_method(owner, methods):
        return
    store.setdefault((figure, ridge, owner), Series()).add(length, count, klass, color, title)


def _absorb_bed(
    store: dict[tuple[str, str, str], Series],
    *,
    layout: str,
    label: str,
    path: Path,
    methods: list[str] | None,
) -> None:
    panel, ridge = _panel_and_ridge(label)
    if not ridge:
        raise ValueError(f"BED spec needs a name before '=': {label}={path}")
    owner = ""
    if layout == "grid":
        ridge = _display_method(ridge)
        owner = ridge
        if not _keep_method(ridge, methods):
            return
    series = store.setdefault((panel, ridge, owner), Series())
    for length, n in _hist_from_bed(path).items():
        series.add(length, n, "", "", "")


def _order_ridges(names: list[str], requested: list[str] | None, *, canonical: bool,
                  alias: bool = False) -> list[str]:
    present = list(dict.fromkeys(names))

    def matches(name: str, want: str) -> bool:
        if name == want:
            return True
        return alias and _match_method(name, want)

    if requested:
        ordered: list[str] = []
        used: set[str] = set()
        for want in requested:
            found = False
            for name in present:
                if name in used:
                    continue
                if matches(name, want):
                    ordered.append(name)
                    used.add(name)
                    found = True
                    break
            if not found:
                ordered.append(want)
        return ordered
    if not canonical:
        return present
    index = {T.normalize_method_name(name): i for i, name in enumerate(CANONICAL)}
    first = {name: i for i, name in enumerate(present)}

    def key(name: str) -> tuple:
        canon = T.normalize_method_name(name)
        if canon in index:
            return (0, index[canon], first[name])
        return (1, first[name])

    return sorted(present, key=key)


def _collect(
    *,
    layout: str,
    hists: list[tuple[str, str]],
    beds: list[str],
    methods: list[str] | None,
    panels: list[str] | None,
    class_tsv: str | None,
) -> tuple[list[str], dict[str, list[tuple[str, str, Series]]], dict[str, str]]:
    store: dict[tuple[str, str, str], Series] = {}
    for label, path in hists:
        header, rows = _read_table(Path(path))
        if not rows:
            raise ValueError(f"histogram has no rows: {path}")
        folded = {name.lower() for name in header}
        if not (folded & {n.lower() for n in LENGTH_COLS}) or not (folded & {n.lower() for n in COUNT_COLS}):
            raise ValueError(
                f"{path} needs length_bp and n columns; found {', '.join(header) or '(none)'}"
            )
        if layout == "grid":
            has_axis = folded & {n.lower() for n in PANEL_COLS + NAME_COLS + METHOD_COLS}
            if not has_axis and not label:
                raise ValueError(
                    f"{path} needs a panel or method column (or pass it as LABEL=path)"
                )
        elif layout == "ranked":
            has_group = folded & {n.lower() for n in NAME_COLS + PANEL_COLS + METHOD_COLS}
            if not has_group and not label:
                raise ValueError(
                    f"{path} needs a name, cell_type, or panel column to draw ridges"
                )
        for row in rows:
            _absorb_row(store, layout=layout, default_panel=label, row=row, methods=methods)
    for spec in beds:
        label, path = _split_spec(spec)
        if not path:
            raise ValueError(f"BED spec needs a path: {spec}")
        if not label:
            raise ValueError(f"BED spec needs PANEL:RIDGE=path (or RIDGE=path): {spec}")
        _absorb_bed(store, layout=layout, label=label, path=Path(path), methods=methods)

    if not store:
        raise ValueError("no footprint lengths matched the requested methods and panels")

    owners = {method for (_panel, _ridge, method) in store if method}
    if layout == "ranked" and len(owners) > 1:
        names = ", ".join(sorted(owners))
        raise ValueError(
            "ranked layout draws one method; pass methods with a single caller "
            f"(found {names})"
        )

    classes = _load_classes(class_tsv)
    grouped: dict[str, list[tuple[str, str, Series]]] = defaultdict(list)
    titles: dict[str, str] = {}
    for (panel, ridge, method), series in store.items():
        if classes.get(ridge):
            klass, color = classes[ridge]
            if klass and not series.klass:
                series.klass = klass
            if color and not series.color:
                series.color = color
        grouped[panel].append((ridge, method, series))
        if series.title and panel not in titles:
            titles[panel] = series.title

    panel_names = _order_ridges(list(grouped), panels, canonical=False)
    for name in panel_names:
        grouped.setdefault(name, [])
    if not any(grouped.get(name) for name in panel_names):
        raise ValueError("no footprint lengths matched the requested panels")
    return panel_names, grouped, titles


def _scale(groups: list[dict[int, int]], xmax: float | None, log_scale: str) -> tuple[float, float, bool]:
    if log_scale == "on":
        return 1.0, float(xmax or 3000.0), True
    if xmax is not None and log_scale == "off":
        return 0.0, float(xmax), False
    upper: list[float] = []
    for counts in groups:
        if sum(counts.values()) < 100:
            continue
        q99 = _quantile(counts, 0.99)
        if q99 is not None:
            upper.append(q99)
    if log_scale != "off" and upper and max(upper) >= 120:
        return 1.0, float(xmax or 3000.0), True
    hi = max(upper) if upper else (float(xmax) if xmax else 80.0)
    if xmax is not None:
        hi = float(xmax)
    else:
        hi = min(max(hi * 1.08, 80.0), 120.0)
    return 0.0, hi, False


def _ticks(lo: float, hi: float, log: bool) -> list[float]:
    if log:
        return [tick for tick in (1, 10, 100, 1000) if lo <= tick <= hi]
    if hi <= 120:
        return [tick for tick in (0, 20, 40, 60, 80, 100, 120) if lo <= tick <= hi + 1e-6]
    return [tick for tick in (0, 50, 100, 150, 200) if lo <= tick <= hi + 1e-6]


def _letters(n: int) -> list[str]:
    return [chr(ord("a") + i) for i in range(n)]


def _save(fig, stem: Path) -> list[str]:
    stem.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(stem.with_suffix(".pdf"))
    fig.savefig(stem.with_suffix(".svg"))
    fig.savefig(stem.with_suffix(".png"), dpi=300)
    plt.close(fig)
    return [str(stem.with_suffix(ext)) for ext in (".png", ".pdf", ".svg")]


def _write_hist(path: Path, panels: list[str], grouped, *, ranked: bool) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        if ranked:
            handle.write("panel\tname\tclass\tlength_bp\tn\n")
        else:
            handle.write("panel\tmethod\tlength_bp\tn\n")
        for panel in panels:
            for ridge, _method, series in grouped.get(panel, []):
                label = series.klass if ranked else ""
                for length in sorted(series.counts):
                    if ranked:
                        handle.write(f"{panel}\t{ridge}\t{label}\t{length}\t{series.counts[length]}\n")
                    else:
                        handle.write(f"{panel}\t{ridge}\t{length}\t{series.counts[length]}\n")


def _write_summary(path: Path, panels: list[str], grouped, *, ranked: bool) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        if ranked:
            handle.write("panel\trank\tname\tclass\tn\tmedian\tq25\tq75\n")
        else:
            handle.write("panel\tmethod\tn\tmedian\n")
        for panel in panels:
            rows = list(grouped.get(panel, []))
            if ranked:
                rows = sorted(rows, key=lambda item: (-item[2].n, item[0]))
            for rank, (ridge, _method, series) in enumerate(rows, start=1):
                median = _quantile(series.counts, 0.5)
                med = "" if median is None else f"{median:.0f}"
                if ranked:
                    q25 = _quantile(series.counts, 0.25)
                    q75 = _quantile(series.counts, 0.75)
                    handle.write(
                        f"{panel}\t{rank}\t{ridge}\t{series.klass}\t{series.n}\t{med}\t"
                        f"{'' if q25 is None else f'{q25:.0f}'}\t"
                        f"{'' if q75 is None else f'{q75:.0f}'}\n"
                    )
                else:
                    handle.write(f"{panel}\t{ridge}\t{series.n}\t{med}\n")


def _draw_grid(
    stem: Path,
    panels: list[str],
    grouped: dict[str, list[tuple[str, str, Series]]],
    titles: dict[str, str],
    *,
    methods: list[str] | None,
    lo: float,
    hi: float,
    log_x: bool,
    sigma: float,
) -> None:
    present = [ridge for panel in panels for ridge, _method, _series in grouped.get(panel, [])]
    ridges = _order_ridges(present, methods, canonical=True, alias=True)
    if not ridges:
        raise ValueError("no methods to draw")
    n_methods = len(ridges)
    n_panels = len(panels)
    ncol = min(4, n_panels)
    nrow = math.ceil(n_panels / ncol)
    plot_h = 4.0 * n_methods if n_methods >= 8 else max(18.0, 7.0 * n_methods)
    left, right, ylab, col_gap = 0.6, 0.8, 16.4, 1.5
    plot_w = (FIG_W - left - right - ylab - (ncol - 1) * col_gap) / ncol
    top, bottom = 0.8, 4.0
    xlabel, xtick, title_h, row_gap = 3.6, 4.4, 4.4, 2.2
    fig_h = top + bottom + xlabel + nrow * (title_h + plot_h + xtick) + (nrow - 1) * row_gap
    label_pt = 5.0
    step, peak = 1.0, 0.86

    _apply_style()
    fig = plt.figure(figsize=(_inches(FIG_W), _inches(fig_h)))
    colors = {name: _method_color(name, i) for i, name in enumerate(ridges)}

    def origin(index: int) -> tuple[float, float]:
        col = index % ncol
        row = index // ncol
        x = left + ylab + col * (plot_w + col_gap)
        y = bottom + xlabel + (nrow - 1 - row) * (title_h + plot_h + xtick + row_gap) + xtick
        return x, y

    for index, panel in enumerate(panels):
        x, y = origin(index)
        ax = fig.add_axes(_axes_rect(FIG_W, fig_h, x, y, plot_w, plot_h))
        if log_x:
            ax.set_xscale("log")
        by_ridge = {ridge: series for ridge, _method, series in grouped.get(panel, [])}
        for rank, method in enumerate(reversed(ridges)):
            y0 = rank * step
            ax.plot([lo, hi], [y0, y0], color=BASELINE, lw=0.35, zorder=1, solid_capstyle="butt")
            series = by_ridge.get(method)
            if series is None:
                continue
            curve = _curve(series.counts, sigma)
            if curve is None:
                continue
            xs, ys = curve
            keep = (xs >= max(lo, 1.0 if log_x else lo)) & (xs <= hi) & (ys > 0)
            if not np.any(keep):
                continue
            xs, ys = xs[keep], ys[keep]
            z = 2 + rank
            ax.fill_between(xs, y0, y0 + ys * peak, facecolor=colors[method],
                            edgecolor="white", linewidth=0.35, zorder=z)
            ax.plot(xs, y0 + ys * peak, color=colors[method], lw=0.4, zorder=z + 0.2,
                    solid_capstyle="round")
            median = _quantile(series.counts, 0.5)
            if median is not None and lo < median < hi and series.n >= MIN_MEDIAN:
                ax.plot([median, median], [y0, y0 + 0.34], color=INK, lw=0.45,
                        zorder=z + 0.4, solid_capstyle="butt")
        ax.set_xlim(lo, hi)
        ax.set_ylim(-0.28, (n_methods - 1) * step + peak + 0.08)
        ax.set_yticks([(n_methods - 1 - i) * step for i in range(n_methods)])
        if index % ncol == 0:
            ax.set_yticklabels(list(ridges), fontsize=label_pt, fontfamily="sans-serif", color=TEXT)
        else:
            ax.set_yticklabels([])
        ticks = _ticks(lo, hi, log_x)
        ax.xaxis.set_major_locator(FixedLocator(ticks))
        ax.xaxis.set_major_formatter(FuncFormatter(lambda value, _pos: f"{value:.0f}"))
        ax.xaxis.set_minor_formatter(NullFormatter())
        ax.minorticks_off()
        ax.tick_params(axis="y", length=0, pad=1.2)
        ax.tick_params(axis="x", length=2.0, width=0.4, labelsize=label_pt, pad=1.0, colors=TEXT)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(INK)
        ax.spines["bottom"].set_linewidth(0.45)
        fig.text(x / FIG_W, (y + plot_h + title_h - 0.15) / fig_h, _letters(n_panels)[index],
                 fontsize=PANEL_PT, fontweight="bold", color=INK, ha="left", va="top")
        fig.text((x + plot_w / 2) / FIG_W, (y + plot_h + 0.55) / fig_h,
                 titles.get(panel) or _pretty(panel),
                 fontsize=label_pt, color=INK, ha="center", va="bottom")

    xlab = "Footprint length (bp, log scale)" if log_x else "Footprint length (bp)"
    fig.text(0.5, (bottom + 0.2) / fig_h, xlab, fontsize=label_pt, color=TEXT, ha="center", va="bottom")
    legend = fig.legend(handles=[Line2D([], [], color=INK, linewidth=0.9, label="Median")],
                        loc="lower center", bbox_to_anchor=(0.5, 0.3 / fig_h),
                        frameon=False, fontsize=label_pt, handlelength=1.4)
    for text in legend.get_texts():
        text.set_color(TEXT)
    _save(fig, stem)


def _ranked_rows(
    rows: list[tuple[str, str, Series]],
    top_n: int,
) -> list[tuple[str, str, Series]]:
    ordered = sorted(rows, key=lambda item: (-item[2].n, item[0]))
    if top_n > 0:
        ordered = ordered[:top_n]
    return ordered


def _draw_ranked(
    stem: Path,
    panels: list[str],
    grouped: dict[str, list[tuple[str, str, Series]]],
    titles: dict[str, str],
    *,
    top_n: int,
    xmax: float,
    sigma: float,
    method_name: str,
) -> None:
    chosen = {panel: _ranked_rows(grouped.get(panel, []), top_n) for panel in panels}
    if not any(chosen.values()):
        raise ValueError("no groups to draw")
    max_n = max(len(rows) for rows in chosen.values())
    label_pt = 6.0
    step, peak = 1.0, 0.9
    plot_h = max(36.0, 8.5 * max_n)
    n_panels = len(panels)
    max_chars = 1
    for rows in chosen.values():
        for ridge, _method, _series in rows:
            max_chars = max(max_chars, len(ridge))
    left, right = 1.0, 1.2
    med, gap = 9.0, (5.0 if n_panels > 1 else 0.0)
    overhead = left + right + (n_panels - 1) * gap + n_panels * med
    ylab_cap = (FIG_W - overhead - n_panels * 28.0) / n_panels
    ylab = min(max(16.0, 1.35 * max_chars), max(16.0, ylab_cap))
    plot_w = (FIG_W - overhead - n_panels * ylab) / n_panels
    top, bottom = 1.0, 0.6
    xlabel, title_h = 7.2, 6.2
    fig_h = top + bottom + xlabel + title_h + plot_h

    class_color: dict[str, str] = {}

    def paint(series: Series, method: str) -> tuple[str, str]:
        label = series.klass or "Unassigned"
        if series.color:
            class_color.setdefault(label, series.color)
            return label, series.color
        if series.klass:
            if label not in class_color:
                class_color[label] = CLASS_CYCLE[len(class_color) % len(CLASS_CYCLE)]
            return label, class_color[label]
        fallback = _method_color(method or method_name or "footprints", 0)
        return "", fallback

    _apply_style()
    fig = plt.figure(figsize=(_inches(FIG_W), _inches(fig_h)))
    for index, panel in enumerate(panels):
        rows = chosen[panel]
        x = left + index * (ylab + plot_w + med + gap) + ylab
        y = bottom + xlabel
        ax = fig.add_axes(_axes_rect(FIG_W, fig_h, x, y, plot_w, plot_h))
        legend: list[tuple[str, str]] = []
        seen: set[str] = set()
        for rank, (ridge, method, series) in enumerate(reversed(rows)):
            y0 = rank * step
            label, color = paint(series, method)
            if label and label not in seen:
                seen.add(label)
                legend.append((label, color))
            ax.plot([0, xmax], [y0, y0], color=BASELINE, lw=0.4, zorder=1, solid_capstyle="butt")
            curve = _curve(series.counts, sigma)
            if curve is not None:
                xs, ys = curve
                keep = xs <= xmax
                xs, ys = xs[keep], ys[keep]
                z = 2 + rank
                ax.fill_between(xs, y0, y0 + ys * peak, facecolor=color, edgecolor="white",
                                linewidth=0.55, zorder=z)
                ax.plot(xs, y0 + ys * peak, color=color, lw=0.65, zorder=z + 0.2, solid_capstyle="round")
            q25, median, q75 = (_quantile(series.counts, p) for p in (0.25, 0.5, 0.75))
            if series.n >= MIN_MEDIAN and q25 is not None and q75 is not None and median is not None:
                z = 2 + rank
                ax.plot([q25, q75], [y0, y0], color=INK, lw=0.9, zorder=z + 0.5, solid_capstyle="butt")
                tick_h = 0.58
                ax.plot([median, median], [y0, y0 + tick_h], color="white", lw=1.7,
                        zorder=z + 0.55, solid_capstyle="butt")
                ax.plot([median, median], [y0, y0 + tick_h], color=INK, lw=0.75,
                        zorder=z + 0.6, solid_capstyle="butt")
                ax.text(xmax + 1.6, y0, f"{median:.0f} bp", ha="left", va="center",
                        fontsize=label_pt, color=TEXT, clip_on=False)
            ax.text(-0.015, y0, ridge, transform=ax.get_yaxis_transform(),
                    ha="right", va="center", fontsize=label_pt, color=INK, clip_on=False)
        ax.set_xlim(0, xmax)
        ax.set_ylim(-0.35, max(0, len(rows) - 1) * step + peak + 0.18)
        step_tick = 10 if xmax <= 100 else (50 if xmax <= 300 else 100)
        ax.set_xticks(list(range(0, int(xmax) + 1, step_tick)))
        ax.set_yticks([])
        ax.tick_params(axis="x", length=2.2, width=0.45, labelsize=label_pt, pad=1.2, colors=TEXT)
        ax.grid(axis="x", color="#F1F3F5", lw=0.4, zorder=0)
        for side in ("top", "right", "left"):
            ax.spines[side].set_visible(False)
        ax.spines["bottom"].set_color(INK)
        ax.spines["bottom"].set_linewidth(0.5)
        fig.text(x / FIG_W, (y + plot_h + title_h - 0.2) / fig_h, _letters(n_panels)[index],
                 fontsize=PANEL_PT, fontweight="bold", color=INK, ha="left", va="top")
        heading = titles.get(panel) or _pretty(panel)
        if panel == "footprints" and method_name:
            heading = method_name
        fig.text((x + 4.6) / FIG_W, (y + plot_h + title_h - 0.35) / fig_h, heading,
                 fontsize=label_pt, color=INK, ha="left", va="top")
        if legend:
            handles = [Patch(facecolor=color, edgecolor="none", label=label) for label, color in legend]
            ax.legend(handles=handles, frameon=False, loc="lower right",
                      bbox_to_anchor=(1.0, 1.012), ncol=len(handles), fontsize=label_pt,
                      handlelength=0.85, handleheight=0.55, borderaxespad=0.0,
                      columnspacing=0.8, labelcolor=TEXT)
    fig.text(0.5, (bottom + 0.15) / fig_h, "Footprint length (bp)",
             fontsize=label_pt, color=TEXT, ha="center", va="bottom")
    _save(fig, stem)


def plot(
    *,
    layout: str,
    outdir: str,
    name: str = "length_ridges",
    hist: str | None = None,
    hist_specs: list[str] | None = None,
    beds: list[str] | None = None,
    methods: list[str] | None = None,
    panels: list[str] | None = None,
    class_tsv: str | None = None,
    top_n: int = 10,
    xmax: float | None = None,
    sigma: float | None = None,
    log_scale: str = "auto",
) -> dict:
    if layout not in {"grid", "ranked"}:
        raise ValueError("layout must be grid or ranked")
    if log_scale not in {"auto", "on", "off"}:
        raise ValueError("log_scale must be auto, on, or off")
    hists: list[tuple[str, str]] = []
    if hist:
        hists.append(("", hist))
    for spec in hist_specs or []:
        label, path = _split_spec(spec)
        if not path:
            raise ValueError(f"histogram spec needs a path: {spec}")
        hists.append((label, path))
    bed_list = [spec for spec in (beds or []) if spec]
    if not hists and not bed_list:
        raise ValueError("give a histogram TSV or at least one BED spec")
    method_list = [m.strip() for m in (methods or []) if m and m.strip()] or None
    panel_list = [p.strip() for p in (panels or []) if p and p.strip()] or None
    if layout == "ranked" and method_list and len(method_list) != 1:
        raise ValueError("ranked layout takes one method; pass a single methods entry or use layout=grid")

    panel_names, grouped, titles = _collect(
        layout=layout, hists=hists, beds=bed_list, methods=method_list,
        panels=panel_list, class_tsv=class_tsv,
    )
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    stem = out / name
    sigma_used = float(sigma if sigma is not None else (1.0 if layout == "grid" else 0.6))
    owners = sorted({method for rows in grouped.values() for _ridge, method, _series in rows if method})
    if layout == "grid":
        counts = [series.counts for rows in grouped.values() for _r, _m, series in rows]
        lo, hi, log_x = _scale(counts, xmax, log_scale if layout == "grid" else "off")
        _draw_grid(stem, panel_names, grouped, titles, methods=method_list,
                   lo=lo, hi=hi, log_x=log_x, sigma=sigma_used)
        drawn_methods = _order_ridges(
            [ridge for rows in grouped.values() for ridge, _m, _s in rows],
            method_list, canonical=True, alias=True,
        )
    else:
        for panel in panel_names:
            grouped[panel] = _ranked_rows(grouped.get(panel, []), top_n)
        log_x = False
        hi = float(xmax if xmax is not None else 70.0)
        lo = 0.0
        method_name = method_list[0] if method_list else (owners[0] if len(owners) == 1 else "")
        _draw_ranked(stem, panel_names, grouped, titles, top_n=top_n, xmax=hi,
                     sigma=sigma_used, method_name=method_name)
        drawn_methods = [method_name] if method_name else []

    hist_path = stem.with_name(stem.name + "_hist.tsv")
    summary_path = stem.with_name(stem.name + "_summary.tsv")
    _write_hist(hist_path, panel_names, grouped, ranked=layout == "ranked")
    _write_summary(summary_path, panel_names, grouped, ranked=layout == "ranked")
    figures = [str(stem.with_suffix(ext)) for ext in (".png", ".pdf", ".svg")]
    return {
        "ok": True,
        "layout": layout,
        "methods": drawn_methods,
        "panels": panel_names,
        "figures": figures,
        "tables": [str(hist_path), str(summary_path)],
        "xmax": hi,
        "xmin": lo,
        "log_x": log_x,
        "sigma": sigma_used,
        "top_n": top_n if layout == "ranked" else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--layout", default="grid", choices=["grid", "ranked"])
    parser.add_argument("--hist", help="histogram TSV (panel/method or name, length_bp, n)")
    parser.add_argument("--hist-spec", action="append", default=[],
                        help="LABEL=path; LABEL is the panel when the file has none")
    parser.add_argument("--bed", action="append", default=[],
                        help="PANEL:RIDGE=path, or RIDGE=path. RIDGE is the method in grid layout")
    parser.add_argument("--method", action="append", default=[],
                        help="method to draw; repeat. One name draws that method only")
    parser.add_argument("--panel", action="append", default=[], help="panel order; repeat")
    parser.add_argument("--class-tsv", help="name/cell_type, class, optional class_color")
    parser.add_argument("--top-n", type=int, default=10, help="ranked layout: groups per panel (0 = all)")
    parser.add_argument("--xmax", type=float)
    parser.add_argument("--sigma", type=float)
    parser.add_argument("--log-scale", default="auto", choices=["auto", "on", "off"])
    parser.add_argument("--outdir", required=True)
    parser.add_argument("--name", default="length_ridges")
    args = parser.parse_args()

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    summary: dict = {"ok": False, "figures": [], "layout": args.layout}
    try:
        if args.top_n < 0:
            raise ValueError("top_n must be >= 0")
        if args.xmax is not None and args.xmax <= 0:
            raise ValueError("xmax must be > 0")
        if args.sigma is not None and args.sigma < 0:
            raise ValueError("sigma must be >= 0")
        summary.update(plot(
            layout=args.layout,
            outdir=str(outdir),
            name=args.name,
            hist=args.hist,
            hist_specs=args.hist_spec,
            beds=args.bed,
            methods=args.method,
            panels=args.panel,
            class_tsv=args.class_tsv,
            top_n=args.top_n,
            xmax=args.xmax,
            sigma=args.sigma,
            log_scale=args.log_scale,
        ))
    except (ValueError, OSError) as exc:
        summary["error"] = str(exc)
        log(f"ERROR: {exc}")
    (outdir / "plot.json").write_text(json.dumps(summary, indent=2))
    return 0 if summary.get("ok") else 3


if __name__ == "__main__":
    raise SystemExit(main())
