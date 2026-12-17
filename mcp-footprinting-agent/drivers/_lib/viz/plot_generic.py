#!/usr/bin/env python3
"""Simple, general-purpose table / JSON plotting.

Reads one numbers file from the execution host — a TSV/CSV table, or a JSON object
like `metrics.json` — and draws one simple figure: `bar`, `line`, `scatter`,
`heatmap`, or `box`. Meant for the common case where something just needs to be a
PNG (a pipeline metrics file, an LDSC/GWAS result table, an arbitrary TSV the user
points at) without writing a new benchmark-specific panel.

Styling comes from plot_theme.py, so a quick figure still matches the manuscript's
conventions.

Unlike plot_evaluation.py this never assumes a schema: columns are picked from what
is in the file (or from --x/--y), and a missing numeric column is an error listing
the columns that do exist — never a silently empty plot.

Writes `{outdir}/{name}.png` and `{outdir}/plot.json`. plot.json always exists, even
on failure, so the caller can report the reason without scraping stderr.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plot_theme as T

# Categorical cycle. Deliberately local (not added to plot_theme.py) so that file
# stays a byte-identical copy of the benchmark's own and can be re-synced.
CYCLE = ["#0072B2", "#D55E00", "#009E73", "#CC79A7", "#E69F00", "#56B4E9",
         "#8C564B", "#7B3FA0", "#5F9E6E", "#A6761D"]

# Values treated as "no number". Anything that fails float() is also None.
_NULLS = {"", "na", "n/a", "nan", "none", "null", "-", ".", "inf", "-inf"}

_BAR_AGG = {"max", "min", "sum", "mean", "first", "none"}


def log(m: str) -> None:
    sys.stderr.write(f"[plot] {m}\n")


def to_float(v: object) -> float | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return float(v)
    if isinstance(v, (int, float)):
        return float(v) if math.isfinite(float(v)) else None
    s = str(v).strip()
    if s.lower() in _NULLS:
        return None
    try:
        f = float(s)
    except ValueError:
        return None
    return f if math.isfinite(f) else None


def _fmt(v: object) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    return str(v)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _json_to_table(data: object) -> tuple[list[str], list[list[str]]]:
    if isinstance(data, list):
        if not data:
            return [], []
        if all(isinstance(r, dict) for r in data):
            header: list[str] = []
            for r in data:
                for k in r:
                    if k not in header:
                        header.append(k)
            return header, [[_fmt(r.get(k)) for k in header] for r in data]
        return ["value"], [[_fmt(v)] for v in data]

    if isinstance(data, dict):
        items = list(data.items())
        # Columnar: {col: [v, v, ...], ...} with equal lengths.
        if items and all(isinstance(v, list) for _, v in items):
            n = len(items[0][1])
            if all(len(v) == n for _, v in items):
                header = [str(k) for k, _ in items]
                rows = [[_fmt(items[j][1][i]) for j in range(len(items))]
                        for i in range(n)]
                return header, rows
        # Records: {name: {col: v, ...}, ...} -> one level flattened.
        if items and all(isinstance(v, dict) for _, v in items):
            header = ["key"]
            for _, sub in items:
                for k in sub:
                    if str(k) not in header:
                        header.append(str(k))
            rows = [[str(k)] + [_fmt(sub.get(h)) for h in header[1:]]
                    for k, sub in items]
            return header, rows
        # Mapping of scalars -> (key, value). Non-scalars are skipped with a note.
        kv = [(str(k), v) for k, v in items if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if kv:
            skipped = [str(k) for k, v in items if not (isinstance(v, (int, float)) and not isinstance(v, bool))]
            if skipped:
                log(f"skipping non-numeric keys in JSON object: {', '.join(skipped[:8])}"
                    + (" ..." if len(skipped) > 8 else ""))
            return ["key", "value"], [[k, _fmt(v)] for k, v in kv]
    raise ValueError("JSON is not a table: expected a list of records, a columnar "
                     "mapping, or an object of numbers")


def read_table(path: str, delimiter: str = "auto") -> tuple[list[str], list[list[str]]]:
    p = Path(path)
    text = p.read_text(errors="replace")
    stripped = text.lstrip()
    if p.suffix.lower() == ".json" or stripped[:1] in "[{":
        try:
            data = json.loads(text)
        except ValueError as e:
            raise ValueError(f"not valid JSON: {e}") from e
        header, rows = _json_to_table(data)
        if not header:
            raise ValueError("JSON held no rows to plot")
        return header, rows

    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        raise ValueError("file has no data rows")
    first = lines[0]
    if delimiter == "auto":
        if "\t" in first:
            delim: str | None = "\t"
        elif "," in first:
            delim = ","
        else:
            delim = None  # whitespace
    else:
        delim = {"tab": "\t", "comma": ",", "space": None}.get(delimiter, delimiter)

    if delim is None:
        rows = [ln.split() for ln in lines]
    else:
        rows = list(csv.reader(lines, delimiter=delim))
    rows = [r for r in rows if any(c.strip() for c in r)]
    if not rows:
        raise ValueError("file has no data rows")
    header = [h.strip() for h in rows[0]]
    body = [[c.strip() for c in r] for r in rows[1:]]
    # Pad ragged rows so column lookups never raise.
    width = len(header)
    body = [(r + [""] * width)[:width] for r in body]
    return header, body


def numeric_columns(header: list[str], rows: list[list[str]]) -> list[str]:
    out = []
    for j, name in enumerate(header):
        vals = [to_float(r[j]) for r in rows]
        nonempty = [v for v in vals if v is not None]
        if nonempty and len(nonempty) >= max(1, int(0.6 * len(vals))):
            out.append(name)
    return out


def column(header: list[str], rows: list[list[str]], name: str) -> list[str]:
    if name not in header:
        raise ValueError(f"no column {name!r}; columns are: {', '.join(header)}")
    j = header.index(name)
    return [r[j] for r in rows]


# ---------------------------------------------------------------------------
# Panels
# ---------------------------------------------------------------------------

def _style_axes(ax) -> None:
    ax.grid(axis="y", color=T.UI_COLORS.grid, linewidth=0.5)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)


def _order(labels: list[str], series: list[list[float | None]], agg: str) -> list[int]:
    if agg == "none":
        return list(range(len(labels)))

    def key(i: int) -> float:
        vals = [s[i] for s in series if s[i] is not None and math.isfinite(s[i])]
        if not vals:
            return -math.inf
        if agg == "max":
            return max(vals)
        if agg == "min":
            return min(vals)
        if agg == "sum":
            return sum(vals)
        if agg == "mean":
            return sum(vals) / len(vals)
        return -math.inf

    return sorted(range(len(labels)), key=key, reverse=True)


def panel_bar(ax, labels, series, *, agg="max", top=None, annotate=False) -> None:
    order = _order(labels, [s for _, s in series], agg)
    if top:
        order = order[:top]
    xs = np.arange(len(order))
    n = max(1, len(series))
    w = 0.8 / n
    for i, (name, vals) in enumerate(series):
        yy = [vals[j] if vals[j] is not None else np.nan for j in order]
        off = (i - (n - 1) / 2) * w
        ax.bar(xs + off, yy, w, label=name, color=CYCLE[i % len(CYCLE)],
               edgecolor=T.UI_COLORS.ink, linewidth=0.5)
        if annotate:
            for x, v in zip(xs + off, yy):
                if v is not None and math.isfinite(v):
                    ax.annotate(f"{v:g}", (x, v), ha="center", va="bottom", fontsize=6,
                                color=T.UI_COLORS.text_muted)
    ax.set_xticks(xs)
    ax.set_xticklabels([labels[j] for j in order], rotation=90)
    if len(series) > 1:
        ax.legend(frameon=False, fontsize=9)
    _style_axes(ax)


def panel_line(ax, x, series, *, log_y=False) -> None:
    xn = [to_float(v) for v in x]
    use_x = all(v is not None for v in xn)
    for i, (name, vals) in enumerate(series):
        xx = xn if use_x else list(range(len(vals)))
        ax.plot(xx, vals, "-o", markersize=3.5, linewidth=1.4,
                color=CYCLE[i % len(CYCLE)], label=name)
    if not use_x:
        ax.set_xticks(range(len(x)))
        ax.set_xticklabels(x, rotation=90)
    if len(series) > 1:
        ax.legend(frameon=False, fontsize=9)
    if log_y:
        ax.set_yscale("log")
    _style_axes(ax)


def panel_scatter(ax, x, series) -> None:
    xn = [to_float(v) for v in x]
    if any(v is None for v in xn):
        raise ValueError("scatter needs a numeric x column; use --x with a numeric "
                         "column or kind=line/bar")
    for i, (name, vals) in enumerate(series):
        ax.scatter(xn, vals, s=26, alpha=0.85, color=CYCLE[i % len(CYCLE)],
                   edgecolor=T.UI_COLORS.ink, linewidth=0.4, label=name, zorder=3)
    if len(series) > 1:
        ax.legend(frameon=False, fontsize=9)
    _style_axes(ax)


def panel_heatmap(ax, row_labels, col_names, matrix, *, transpose=False, annotate=False,
                  mask_diagonal=False, vmax_percentile=None):
    M = np.array(matrix, dtype=float)
    if transpose:
        M = M.T
        row_labels, col_names = col_names, row_labels
    if mask_diagonal:
        if M.shape[0] != M.shape[1]:
            raise ValueError("mask_diagonal needs a square matrix")
        np.fill_diagonal(M, np.nan)
    finite = M[np.isfinite(M)]
    vmin = None
    vmax = None
    if vmax_percentile is not None:
        if not finite.size:
            raise ValueError("vmax_percentile needs at least one finite value")
        pct = float(vmax_percentile)
        if not 0 < pct <= 100:
            raise ValueError("vmax_percentile must be between 0 and 100")
        vmax = float(np.percentile(finite, pct))
        if finite.min() >= 0:
            vmin = 0.0
    cmap = T.accuracy_cmap() if finite.size and finite.min() >= 0 and (
        vmax is not None or finite.max() <= 1) \
        else plt.get_cmap("viridis")
    cmap = cmap.copy()
    cmap.set_bad(T.UI_COLORS.missing_fill)
    im = ax.imshow(np.ma.masked_invalid(M), aspect="auto", cmap=cmap, vmin=vmin, vmax=vmax)
    ax.set_xticks(range(len(col_names)))
    ax.set_xticklabels(col_names, rotation=90)
    ax.set_yticks(range(len(row_labels)))
    ax.set_yticklabels(row_labels)
    if annotate and M.size <= 400:
        for i in range(M.shape[0]):
            for j in range(M.shape[1]):
                if math.isfinite(M[i, j]):
                    ax.text(j, i, f"{M[i, j]:.2g}", ha="center", va="center",
                            fontsize=6, color=T.UI_COLORS.text)
    return im


def panel_box(ax, boxes, *, log_y=False, tick_positions=None,
              tick_labels=None) -> None:
    """boxes: list of (x_position, name, numeric_array); a legend lists the names."""
    order: list[str] = []
    for x, name, vals in boxes:
        vals = [v for v in vals if v is not None and math.isfinite(v)]
        if not vals:
            continue
        if name not in order:
            order.append(name)
        color = CYCLE[order.index(name) % len(CYCLE)]
        ax.boxplot([vals], positions=[x], widths=0.7, patch_artist=True,
                   boxprops={"facecolor": color, "edgecolor": T.UI_COLORS.ink, "alpha": 0.8},
                   medianprops={"color": T.UI_COLORS.ink, "linewidth": 1.2},
                   whiskerprops={"color": T.UI_COLORS.ink, "linewidth": 0.8},
                   capprops={"color": T.UI_COLORS.ink, "linewidth": 0.8},
                   showfliers=False)
    if tick_labels is not None:
        ax.set_xticks(tick_positions if tick_positions is not None else range(len(tick_labels)))
        ax.set_xticklabels(tick_labels, rotation=90)
    if len(order) > 1:
        handles = [plt.Line2D([0], [0], marker="s", linestyle="",
                              color=CYCLE[i % len(CYCLE)], label=n)
                   for i, n in enumerate(order)]
        ax.legend(handles=handles, frameon=False, fontsize=9)
    if log_y:
        ax.set_yscale("log")
    _style_axes(ax)


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def _pick_series(header, rows, xname, ynames, group_name, limit=True):
    if not ynames:
        if limit:
            ynames = [c for c in numeric_columns(header, rows)
                      if c not in {xname, group_name}]
        else:
            # A heatmap keeps every column that has a number. A trait that is
            # missing for many groups is drawn with gaps, not dropped.
            ynames = []
            for name in header:
                if name in {xname, group_name}:
                    continue
                if any(to_float(value) is not None for value in column(header, rows, name)):
                    ynames.append(name)
    if not ynames:
        raise ValueError("no numeric column to plot; name one with --y. "
                         f"columns are: {', '.join(header)}")
    if limit and len(ynames) > 8:
        log(f"plotting the first 8 of {len(ynames)} numeric columns; name fewer with --y")
        ynames = ynames[:8]
    labels = column(header, rows, xname) if xname else [str(i) for i in range(len(rows))]
    series = [(name, [to_float(v) for v in column(header, rows, name)]) for name in ynames]
    groups = column(header, rows, group_name) if group_name else None
    return labels, series, groups


def run(a) -> dict:
    header, rows = read_table(a.input, a.delimiter)
    if a.x and a.x not in header:
        raise ValueError(f"no column {a.x!r}; columns are: {', '.join(header)}")
    ynames = []
    for item in a.y or []:
        ynames.extend([t for t in str(item).replace(" ", "").split(",") if t])
    for name in ynames:
        if name not in header:
            raise ValueError(f"no column {name!r}; columns are: {', '.join(header)}")
    xname = a.x
    if xname is None and header:
        # Prefer a non-numeric first column as the label axis (categories), else index.
        xname = header[0] if header[0] not in numeric_columns(header, rows) else None
    group = a.group
    labels, series, groups = _pick_series(
        header, rows, xname, ynames, group, limit=a.kind not in {"heatmap", "hexbin"})

    kind = a.kind
    if kind == "auto":
        x_num = xname is not None and xname in numeric_columns(header, rows)
        kind = "line" if x_num else "bar"

    agg = a.sort if a.sort is not None else ("max" if kind == "bar" else "none")
    if agg not in _BAR_AGG:
        raise ValueError(f"unknown sort {agg!r}; use one of {', '.join(sorted(_BAR_AGG))}")

    figsize = (8.5, 4.8)
    if a.figsize:
        try:
            w, h = str(a.figsize).replace("x", ",").split(",")
            figsize = (float(w), float(h))
        except ValueError as e:
            raise ValueError(f"bad --figsize {a.figsize!r}; use W,H") from e

    T.apply_style()
    fig, ax = plt.subplots(figsize=figsize, layout="constrained")
    if kind == "bar":
        panel_bar(ax, labels, series, agg=agg, top=a.top, annotate=a.annotate)
    elif kind == "line":
        panel_line(ax, labels, series, log_y=a.log_y)
    elif kind == "scatter":
        panel_scatter(ax, labels, series)
    elif kind == "heatmap":
        matrix = [[v if v is not None else np.nan for v in vals] for _, vals in series]
        im = panel_heatmap(ax, labels, [n for n, _ in series], matrix,
                           transpose=a.transpose, annotate=a.annotate,
                           mask_diagonal=a.mask_diagonal,
                           vmax_percentile=a.vmax_percentile)
        fig.colorbar(im, ax=ax, shrink=0.8)
    elif kind == "hexbin":
        if len(series) < 2:
            raise ValueError("hexbin needs two numeric columns; name them with --y")
        pairs = [(x, y) for x, y in zip(series[0][1], series[1][1])
                 if x is not None and y is not None]
        if not pairs:
            raise ValueError("hexbin has no finite pairs")
        gridsize = int(a.gridsize or 30)
        if gridsize < 2:
            raise ValueError("gridsize must be at least 2")
        bins = ax.hexbin([p[0] for p in pairs], [p[1] for p in pairs],
                         gridsize=gridsize, mincnt=1, cmap="viridis")
        fig.colorbar(bins, ax=ax, shrink=0.8, label="pairs per hexagon")
        ax.set_xlabel(series[0][0])
        ax.set_ylabel(series[1][0])
        _style_axes(ax)
    elif kind == "box":
        if groups:
            glabels = sorted({g for g in groups})
            names = [n for n, _ in series]
            n = max(1, len(series))
            w = 0.8 / n
            boxes = []
            for gi, g in enumerate(glabels):
                for si, (name, vals) in enumerate(series):
                    x = gi + (si - (n - 1) / 2) * w
                    boxes.append((x, name,
                                  [v for j, v in enumerate(vals)
                                   if groups[j] == g and v is not None]))
            panel_box(ax, boxes, log_y=a.log_y,
                      tick_positions=list(range(len(glabels))), tick_labels=glabels)
        else:
            boxes = [(i, name, [v for v in vals if v is not None])
                     for i, (name, vals) in enumerate(series)]
            panel_box(ax, boxes, log_y=a.log_y,
                      tick_positions=list(range(len(series))),
                      tick_labels=[n for n, _ in series])
    else:
        raise ValueError(f"unknown kind {kind!r}")

    if a.title:
        ax.set_title(a.title)
    if a.xlabel:
        ax.set_xlabel(a.xlabel)
    ylabel = a.ylabel or (series[0][0] if len(series) == 1 else None)
    if ylabel:
        ax.set_ylabel(ylabel)

    outdir = Path(a.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    outfile = outdir / f"{a.name}.png"
    fig.savefig(outfile, dpi=int(a.dpi))
    plt.close(fig)
    log(f"wrote {outfile} ({kind})")
    return {
        "ok": True,
        "kind": kind,
        "figure": str(outfile),
        "figures": [str(outfile)],
        "columns": header,
        "numeric_columns": numeric_columns(header, rows),
        "x": xname,
        "y": [n for n, _ in series],
        "n_rows": len(rows),
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--input", required=True, help="TSV/CSV table or JSON object")
    p.add_argument("--outdir", required=True)
    p.add_argument("--name", default="figure", help="figure basename (no extension)")
    p.add_argument("--kind", default="auto",
                   choices=["auto", "bar", "line", "scatter", "heatmap", "box", "hexbin"])
    p.add_argument("--mask-diagonal", action="store_true",
                   help="heatmap: leave a square matrix diagonal blank")
    p.add_argument("--vmax-percentile", type=float,
                   help="heatmap: colour maximum is this percentile of finite cells")
    p.add_argument("--gridsize", type=int, default=30, help="hexbin grid size")
    p.add_argument("--x", help="column for the x axis / row labels")
    p.add_argument("--y", action="append",
                   help="numeric column(s) to plot; repeat or comma-separate")
    p.add_argument("--group", help="categorical column for kind=box")
    p.add_argument("--title")
    p.add_argument("--xlabel")
    p.add_argument("--ylabel")
    p.add_argument("--log-y", action="store_true")
    p.add_argument("--sort", help="bar order: max|min|sum|mean|first|none")
    p.add_argument("--top", type=int, help="keep the top N rows after sorting")
    p.add_argument("--delimiter", default="auto",
                   choices=["auto", "tab", "comma", "space"])
    p.add_argument("--transpose", action="store_true", help="heatmap: flip axes")
    p.add_argument("--annotate", action="store_true", help="draw values on the figure")
    p.add_argument("--figsize", help="W,H inches")
    p.add_argument("--dpi", type=int, default=200)
    a = p.parse_args()

    outdir = Path(a.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    summary: dict = {"ok": False, "figure": None, "figures": [], "input": a.input}
    try:
        summary.update(run(a))
    except (ValueError, OSError) as e:
        summary["error"] = str(e)
        log(f"ERROR: {e}")
    (outdir / "plot.json").write_text(json.dumps(summary, indent=2))
    return 0 if summary.get("ok") else 3


if __name__ == "__main__":
    raise SystemExit(main())
