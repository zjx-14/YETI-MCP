#!/usr/bin/env python3
"""Plot evaluate-stage results — one caller or several side by side.

Reads what the evaluate stage actually writes (pipelines/benchmark_evaluate/
evaluate.py): `metrics.json` carrying auprc_global / precision_global /
recall_global / f1_global / auprc_per_tf plus a `per_tf_metrics_by_tf` map, and
the sidecar TSV with columns tf, auprc, precision, recall, f1.

Styling comes from plot_theme.py, vendored unchanged from the benchmark's own
analysis directory, so a figure produced here is the same colour and shape as the
manuscript figures: warm hues for motif-agnostic callers, cool for motif-informed, with the
established name aliases (HINT -> RGT-HINT and so on).

Panels:
  per-TF AUPRC       what a single caller achieved on each TF, sorted
  precision/recall   per TF, so the trade-off is visible rather than collapsed
  caller comparison  global and per-TF AUPRC across runs (needs 2+ runs)
  per-TF heatmap     callers x TFs, which is where caller-specific strengths show
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import plot_theme as T

# Colours for callers the vendored theme predates. Kept HERE rather than added to
# plot_theme.py so that file stays a byte-identical copy of the benchmark's own
# and can be re-synced without losing local edits.
# TRAIL is deliberately outside both cohorts' hues (warm = motif-agnostic, cool =
# motif-informed) so a new method reads as new rather than as one of the compared set.
EXTRA_COLORS = {"TRAIL": "#7B3FA0"}

# Suffixes run directories pick up from the pipeline stages.
_RUN_SUFFIXES = ("_eval", "_evaluate", "_motif", "_metrics", "_run")


def caller_from_run_name(name: str) -> str:
    """Recover the caller from a run-directory name.

    Run dirs are named for the run, not the caller — benchmark_caller() produces
    `TRAIL_K562_ATAC`, and its evaluate stage `TRAIL_K562_ATAC_eval`. Passing
    those straight to the theme matched nothing, so every caller was drawn in the
    same fallback colour and the comparison chart was unreadable.
    """
    stem = name
    for suf in _RUN_SUFFIXES:
        if stem.lower().endswith(suf):
            stem = stem[: -len(suf)]
            break
    known = list(T.METHOD_COLORS) + list(T._METHOD_ALIASES) + list(EXTRA_COLORS)
    low = stem.lower().replace("-", "_")
    # Longest match first, so "scPrinter-PRINT" is not shortened to "PRINT".
    for cand in sorted(known, key=len, reverse=True):
        c = cand.lower().replace("-", "_").replace(" ", "")
        if c and (low == c or low.startswith(c + "_") or f"_{c}_" in f"_{low}_"):
            return cand
    return stem


def colour_for(run_name: str) -> str:
    caller = caller_from_run_name(run_name)
    if caller in EXTRA_COLORS:
        return EXTRA_COLORS[caller]
    canon = T.normalize_method_name(caller)
    if canon in EXTRA_COLORS:
        return EXTRA_COLORS[canon]
    return T.method_color(caller)


def label_for(run_name: str) -> str:
    caller = caller_from_run_name(run_name)
    return caller if caller in EXTRA_COLORS else T.normalize_method_name(caller)


def log(m: str) -> None:
    sys.stderr.write(f"[plot-eval] {m}\n")


def load_run(run_dir: Path) -> dict | None:
    """metrics.json plus the per-TF table, from wherever the stage put them."""
    cands = [run_dir / "metrics.json", run_dir / "evaluate" / "metrics.json"]
    cands += sorted(run_dir.glob("**/metrics.json"))[:3]
    mpath = next((c for c in cands if c.is_file()), None)
    if mpath is None:
        log(f"no metrics.json under {run_dir}")
        return None
    try:
        m = json.loads(mpath.read_text())
    except (ValueError, OSError) as e:
        log(f"could not read {mpath}: {e}")
        return None

    per_tf = m.get("per_tf_metrics_by_tf") or {}
    if not per_tf:
        # sidecar TSV: tf, auprc, precision, recall, f1
        for tsv in sorted(mpath.parent.glob("*per_tf*.tsv")):
            rows = [l.split("\t") for l in tsv.read_text().splitlines()[1:] if l.strip()]
            for r in rows:
                if len(r) >= 5:
                    def f(x):
                        try:
                            return float(x)
                        except ValueError:
                            return None
                    per_tf[r[0]] = {"auprc": f(r[1]), "precision": f(r[2]),
                                    "recall": f(r[3]), "f1": f(r[4])}
            if per_tf:
                break
    return {"name": run_dir.name, "path": str(mpath), "metrics": m, "per_tf": per_tf}


def _g(m: dict, *keys):
    for k in keys:
        if m.get(k) is not None:
            return m[k]
    return None


def _metric_label(metric: str) -> str:
    return {"auprc": "AUPRC", "precision": "precision", "recall": "recall",
            "f1": "F1"}.get(metric, metric)


def panel_per_tf(run: dict, out: Path, top: int = 40, metric: str = "auprc") -> Path | None:
    per_tf = {k: v for k, v in run["per_tf"].items() if v.get(metric) is not None}
    if not per_tf:
        log(f"{run['name']}: no per-TF {metric} to plot")
        return None
    lab = _metric_label(metric)
    items = sorted(per_tf.items(), key=lambda kv: kv[1][metric], reverse=True)[:top]
    tfs = [k for k, _ in items]
    vals = [v[metric] for _, v in items]
    colour = colour_for(run["name"])

    fig, ax = plt.subplots(figsize=(max(6, len(tfs) * 0.28), 4.2))
    ax.bar(range(len(tfs)), vals, color=colour, edgecolor=T.UI_COLORS.ink, linewidth=0.5)
    gl = _g(run["metrics"], f"{metric}_global")
    if gl is not None:
        ax.axhline(gl, color=T.UI_COLORS.divider_strong, linestyle="--", linewidth=1.0,
                   label=f"global {lab} = {gl:.3f}")
        ax.legend(frameon=False, loc="upper right")
    ax.set_xticks(range(len(tfs)))
    ax.set_xticklabels(tfs, rotation=90)
    ax.set_ylabel(lab)
    ax.set_title(f"{label_for(run['name'])} — {lab} per TF"
                 + (f" (top {top})" if len(per_tf) > top else ""))
    ax.set_ylim(0, max(1.0, max(vals) * 1.1))
    # An all-zero panel is a correct rendering of a degenerate result and looks
    # exactly like a broken one — empty axes, no bars. Measured: HINT annotated 8
    # of 712 footprints, 3 of them on the only evaluated TF, and every metric came
    # back 0. Say which it is on the figure itself, since the figure is what gets
    # pasted into a slide without the metrics.json beside it.
    if all(v == 0 for v in vals):
        ax.text(0.5, 0.5, f"all {lab} = 0 across {len(vals)} TF(s)\n"
                          f"not a plotting failure — check the {metric} inputs",
                transform=ax.transAxes, ha="center", va="center",
                fontsize=9, color=T.UI_COLORS.text_muted)
    ax.grid(axis="y", color=T.UI_COLORS.grid, linewidth=0.5)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)
    return out


def panel_precision_recall(run: dict, out: Path) -> Path | None:
    pts = [(v["recall"], v["precision"], k) for k, v in run["per_tf"].items()
           if v.get("recall") is not None and v.get("precision") is not None]
    if not pts:
        return None
    colour = colour_for(run["name"])
    fig, ax = plt.subplots(figsize=(5.0, 4.6))
    ax.scatter([p[0] for p in pts], [p[1] for p in pts], s=34, color=colour,
               edgecolor=T.UI_COLORS.ink, linewidth=0.5, alpha=0.85, zorder=3)
    # Iso-F1 contours: precision and recall trade off, and a bare scatter hides
    # which points are actually equivalent.
    xs = np.linspace(0.01, 1, 200)
    for f1 in (0.2, 0.4, 0.6, 0.8):
        ys = f1 * xs / np.clip(2 * xs - f1, 1e-9, None)
        ok = (ys > 0) & (ys <= 1)
        ax.plot(xs[ok], ys[ok], color=T.UI_COLORS.grid, linewidth=0.8, zorder=1)
        if ok.any():
            ax.annotate(f"F1={f1:g}", (xs[ok][-1], ys[ok][-1]), fontsize=7,
                        color=T.UI_COLORS.text_muted)
    ax.set_xlabel("recall"); ax.set_ylabel("precision")
    ax.set_xlim(0, 1); ax.set_ylim(0, 1)
    ax.set_title(f"{label_for(run['name'])} — per-TF precision vs recall")
    ax.grid(color=T.UI_COLORS.grid, linewidth=0.4)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)
    return out


def panel_compare(runs: list[dict], out: Path,
                  metrics: list[str] | None = None) -> Path | None:
    if len(runs) < 2:
        return None
    default = [("auprc_global", "AUPRC (global)"), ("auprc_per_tf", "AUPRC (per-TF mean)"),
               ("precision_global", "precision"), ("recall_global", "recall")]
    if metrics:
        present = [(k, _metric_label(k)) for k in metrics]
    else:
        present = [(k, lab) for k, lab in default
                   if any(_g(r["metrics"], k) is not None for r in runs)]
    if not present:
        return None
    names = [label_for(r["name"]) for r in runs]
    colours = [colour_for(r["name"]) for r in runs]
    x = np.arange(len(present))
    w = 0.8 / len(runs)

    fig, ax = plt.subplots(figsize=(max(6, len(present) * 1.9), 4.4))
    for i, r in enumerate(runs):
        vals = [(_g(r["metrics"], k) or 0.0) for k, _ in present]
        ax.bar(x + i * w - 0.4 + w / 2, vals, w, label=names[i], color=colours[i],
               edgecolor=T.UI_COLORS.ink, linewidth=0.5)
    ax.set_xticks(x)
    ax.set_xticklabels([lab for _, lab in present])
    ax.set_ylabel("score")
    ax.set_title("Caller comparison")
    ax.legend(frameon=False, ncol=min(len(runs), 4), fontsize=9)
    ax.grid(axis="y", color=T.UI_COLORS.grid, linewidth=0.5)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)
    return out


def panel_heatmap(runs: list[dict], out: Path, top: int = 40,
                  metric: str = "auprc") -> Path | None:
    if len(runs) < 2:
        return None
    lab = _metric_label(metric)
    tfs = sorted({t for r in runs for t, v in r["per_tf"].items() if v.get(metric) is not None})
    if not tfs:
        return None
    # Order TFs by mean value so the easy and hard ones separate visually.
    def mean_metric(t):
        vs = [r["per_tf"].get(t, {}).get(metric) for r in runs]
        vs = [v for v in vs if v is not None]
        return sum(vs) / len(vs) if vs else -1
    tfs = sorted(tfs, key=mean_metric, reverse=True)[:top]
    M = np.full((len(runs), len(tfs)), np.nan)
    for i, r in enumerate(runs):
        for j, t in enumerate(tfs):
            v = r["per_tf"].get(t, {}).get(metric)
            if v is not None:
                M[i, j] = v

    fig, ax = plt.subplots(figsize=(max(6, len(tfs) * 0.3), 1.1 + 0.42 * len(runs)))
    cmap = T.accuracy_cmap()
    cmap.set_bad(T.UI_COLORS.missing_fill)
    im = ax.imshow(np.ma.masked_invalid(M), aspect="auto", cmap=cmap, vmin=0, vmax=1)
    ax.set_xticks(range(len(tfs)))
    ax.set_xticklabels(tfs, rotation=90)
    ax.set_yticks(range(len(runs)))
    ax.set_yticklabels([label_for(r["name"]) for r in runs])
    ax.set_title(f"{lab} per TF")
    fig.colorbar(im, ax=ax, shrink=0.8, label=lab)
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)
    return out


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--run-dir", action="append", default=[],
                   help="a run directory containing metrics.json; repeat to compare")
    p.add_argument("--outdir", required=True)
    p.add_argument("--top-tfs", type=int, default=40)
    p.add_argument("--metrics", action="append", default=[],
                   help="metrics.json key for the comparison panel (repeat; default "
                        "auprc_global/auprc_per_tf/precision_global/recall_global)")
    p.add_argument("--per-tf-metric", default="auprc",
                   help="per-TF metric for the bar panel and heatmap (default auprc)")
    p.add_argument("--panels", default="",
                   help="comma list of per_tf,precision_recall,compare,heatmap "
                        "(default all)")
    a = p.parse_args()

    dirs = [d for d in a.run_dir if d and not d.startswith("{")]
    if not dirs:
        log("ERROR: give at least one --run-dir")
        return 2
    outdir = Path(a.outdir); outdir.mkdir(parents=True, exist_ok=True)
    T.apply_style()
    metric = a.per_tf_metric or "auprc"

    runs = [r for r in (load_run(Path(d)) for d in dirs) if r]
    if not runs:
        log("ERROR: no run had a readable metrics.json — nothing to plot.")
        log("       The evaluate stage writes it; run that first.")
        return 3

    want = {s.strip() for s in (a.panels or "").split(",") if s.strip()}
    def selected(name: str) -> bool:
        return (not want) or (name in want)

    written = []
    for r in runs:
        tag = r["name"].replace("/", "_")
        if selected("per_tf"):
            got = panel_per_tf(r, outdir / f"{tag}.{metric}_per_tf.png", a.top_tfs, metric)
            if got:
                written.append(str(got))
        if selected("precision_recall"):
            got = panel_precision_recall(r, outdir / f"{tag}.precision_recall.png")
            if got:
                written.append(str(got))
    if selected("compare"):
        got = panel_compare(runs, outdir / "caller_comparison.png", a.metrics or None)
        if got:
            written.append(str(got))
    if selected("heatmap"):
        got = panel_heatmap(runs, outdir / f"{metric}_per_tf_heatmap.png", a.top_tfs, metric)
        if got:
            written.append(str(got))

    summary = {"runs": [{"name": r["name"], "metrics_path": r["path"],
                         "auprc_global": _g(r["metrics"], "auprc_global"),
                         "auprc_per_tf": _g(r["metrics"], "auprc_per_tf"),
                         "n_tfs": len(r["per_tf"]),
                         "n_footprints": r["metrics"].get("n_footprints")}
                        for r in runs],
               "per_tf_metric": metric,
               "figures": written}
    (outdir / "plots.json").write_text(json.dumps(summary, indent=2))
    for w in written:
        log(f"wrote {w}")
    if not written:
        log("no figure could be drawn — metrics.json had no per-TF or global scores")
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
