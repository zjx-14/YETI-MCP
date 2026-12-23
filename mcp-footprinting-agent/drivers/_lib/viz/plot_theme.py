#!/usr/bin/env python3
"""Shared color theme for benchmark/analysis figures (active: Revised v2)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
from matplotlib.colors import LinearSegmentedColormap, ListedColormap
from matplotlib.gridspec import GridSpec
from matplotlib.patches import FancyBboxPatch

# ---------------------------------------------------------------------------
# UI
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UI:
    ink: str = "#1D3557"
    text: str = "#2B2D42"
    text_muted: str = "#6C757D"
    grid: str = "#DEE2E6"
    panel_alt: str = "#F8F9FA"
    panel: str = "#FFFFFF"
    missing_fill: str = "#ECEFF1"
    missing_edge: str = "#B0BEC5"
    divider_strong: str = "#263238"
    divider_soft: str = "#90A4AE"
    shape_edge: str = "#1D3557"
    rank_missing: str = "#B0B0B0"
    legend_panel_fill: str = "#E8EEF2"
    row_stripe: str = "#F0F0F0"


UI_COLORS = UI()

# ---------------------------------------------------------------------------
# Method categorical colors
# ---------------------------------------------------------------------------

# Revised v2 (active) — Okabe-Ito family; warm = motif-agnostic, cool = motif-informed
# (see method_cohorts.MOTIF_AGNOSTIC_TOOLS / MOTIF_INFORMED_TOOLS). Composite panel hues
# are fixed in COMPOSITE_COLORS and do not follow method categorical colors.

METHOD_COLORS: dict[str, str] = {
    # Motif-agnostic — warm
    "HINT": "#AD1457",
    "RGT-HINT": "#AD1457",
    "Wellington": "#C62828",
    "DNase2TF": "#D55E00",
    "Neph": "#E69F00",
    "Footprint-tools": "#8C564B",
    "ChromBPNet": "#FF7043",
    "ACCESS-ATAC": "#C2B800",
    "PRINT / seq2PRINT": "#A6761D",
    # Motif-informed — cool
    "TOBIAS": "#3FA7D6",
    "CENTIPEDE": "#2A9D8F",
    "MILLIPEDE": "#7189BF",
    "PIQ": "#0072B2",
    "FLR": "#397D8A",
    "BinDNase": "#264653",
}

_METHOD_ALIASES: dict[str, str] = {
    "HINT(RGT)": "RGT-HINT",
    "HINT": "RGT-HINT",
    "Footprint-tools(vierstra)": "Footprint-tools",
    "Footprint tools": "Footprint-tools",
    "Footprint_tools": "Footprint-tools",
    "FOOTPRINT_TOOLS": "Footprint-tools",
    "ACCESS ATAC": "ACCESS-ATAC",
    "ACCESS_ATAC": "ACCESS-ATAC",
    "DNASE2TF": "DNase2TF",
    "NEPH": "Neph",
    "MILLIPEDE": "MILLIPEDE",
    "Millipede": "MILLIPEDE",
    "FLR(FootprintMixture)": "FLR",
    "FootprintMixture": "FLR",
    "BINDNASE": "BinDNase",
    "BindNase": "BinDNase",
    "RGT_HINT": "RGT-HINT",
    "rgt-hint": "RGT-HINT",
    "rgt_hint": "RGT-HINT",
    "PRINT": "PRINT / seq2PRINT",
    "seq2PRINT": "PRINT / seq2PRINT",
    "scPrinter": "PRINT / seq2PRINT",
    "scPrinter-PRINT": "PRINT / seq2PRINT",
    "scprinter-print": "PRINT / seq2PRINT",
    "scprinter": "PRINT / seq2PRINT",
    "scprinter_benchmark": "PRINT / seq2PRINT",
}

# Backward-compatible alias used by older scripts.
TOOL_COLORS: dict[str, str] = dict(METHOD_COLORS)

# ---------------------------------------------------------------------------
# Semantic colors
# ---------------------------------------------------------------------------

EXPECTATION_PRIMARY = "#2E7D32"
EXPECTATION_SECONDARY = "#E65100"

STATUS_COLORS: tuple[str, str, str] = ("#ECEFF1", "#64B5F6", "#43A047")
STATUS_COLOR = list(STATUS_COLORS)

STATUS_NA_FILL = "#D9D9D9"
STATUS_NA_EDGE = "#BBBBBB"
STATUS_MISSING_FILL = "#F5F5F5"
STATUS_MISSING_EDGE = "#DDDDDD"

# Figure2 / composite semantics — fixed hues (Accuracy / Robustness / Scalability / Integrated Score).
COMPOSITE_COLORS: dict[str, str] = {
    "accuracy": "#0072B2",
    "robustness": "#009E73",
    "scalability": "#E69F00",
    "integrated_score": "#CC79A7",
}

COMPOSITE_SPECS: tuple[tuple[str, str, str], ...] = (
    ("accuracy", "Accuracy", COMPOSITE_COLORS["accuracy"]),
    ("robustness", "Robustness", COMPOSITE_COLORS["robustness"]),
    ("scalability", "Scalability", COMPOSITE_COLORS["scalability"]),
    ("integrated_score", "Integrated Score", COMPOSITE_COLORS["integrated_score"]),
)

BORDA_BAR_COLOR = "#7A9488"  # sage gray-green (Borda column)

COMPLEXITY_COLORS: dict[str, str] = {
    "sublinear": "#009E73",
    "linear": "#56B4E9",
    "quadratic": "#E69F00",
    "superquadratic": "#D55E00",
    "unknown": "#ADB5BD",
}

SAMPLE_COLORS: tuple[str, str] = ("#0072B2", "#D55E00")

# ---------------------------------------------------------------------------
# Name helpers
# ---------------------------------------------------------------------------


def normalize_method_name(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        return raw
    if raw in _METHOD_ALIASES:
        return _METHOD_ALIASES[raw]
    if raw in METHOD_COLORS:
        return raw
    upper = raw.upper()
    for key in METHOD_COLORS:
        if key.upper() == upper:
            return key
    for alias, canonical in _METHOD_ALIASES.items():
        if alias.upper() == upper:
            return canonical
    compact = re.sub(r"[\s_\-]+", "", upper)
    for key in METHOD_COLORS:
        if re.sub(r"[\s_\-]+", "", key.upper()) == compact:
            return key
    return raw


def method_color(name: str, *, default: str | None = None) -> str:
    canonical = normalize_method_name(name)
    if canonical in METHOD_COLORS:
        return METHOD_COLORS[canonical]
    return default if default is not None else UI_COLORS.ink


def method_colors(names: list[str] | tuple[str, ...]) -> list[str]:
    return [method_color(n) for n in names]


# ---------------------------------------------------------------------------
# Continuous colormaps
# ---------------------------------------------------------------------------


def _linear_cmap(name: str, stops: list[tuple[float, str]]) -> LinearSegmentedColormap:
    return LinearSegmentedColormap.from_list(name, stops)


def rank_cmap() -> LinearSegmentedColormap:
    """Neutral blue sequential for generic rank / bubble fill."""
    return _linear_cmap(
        "tfbs_rank",
        [
            (0.0, "#F7FBFC"),
            (0.35, "#B8D4E3"),
            (0.7, "#4A7C8C"),
            (1.0, "#1B3A4B"),
        ],
    )


def accuracy_cmap() -> LinearSegmentedColormap:
    """Figure2 accuracy cells — Okabe-Ito blue sequential."""
    acc = COMPOSITE_COLORS["accuracy"]
    return _linear_cmap(
        "tfbs_accuracy",
        [
            (0.0, "#E8F4FA"),
            (0.35, "#7EB8D4"),
            (0.7, acc),
            (1.0, "#003F5C"),
        ],
    )


def integrated_score_cmap() -> LinearSegmentedColormap:
    """Figure2 Integrated Score cells — MILLIPEDE pink sequential."""
    ov = COMPOSITE_COLORS["integrated_score"]
    return _linear_cmap(
        "tfbs_integrated_score",
        [
            (0.0, "#FAEDF4"),
            (0.35, "#E4A4C4"),
            (0.7, ov),
            (1.0, "#7A3D62"),
        ],
    )


def scalability_cmap() -> LinearSegmentedColormap:
    """Figure2 scalability cells — gold sequential."""
    sc = COMPOSITE_COLORS["scalability"]
    return _linear_cmap(
        "tfbs_scalability",
        [
            (0.0, "#FBF6EB"),
            (0.35, "#E8C07A"),
            (0.7, sc),
            (1.0, "#8B5A00"),
        ],
    )


def ldsc_cmap() -> LinearSegmentedColormap:
    return _linear_cmap(
        "tfbs_ldsc",
        [
            (0.0, "#FFF8E7"),
            (0.35, "#F4A261"),
            (0.7, "#E76F51"),
            (1.0, "#9D0208"),
        ],
    )


def gchromvar_cmap() -> LinearSegmentedColormap:
    return _linear_cmap(
        "tfbs_gchromvar",
        [
            (0.0, "#457B9D"),
            (0.5, "#F8F9FA"),
            (1.0, "#E76F51"),
        ],
    )


def robustness_cmap() -> LinearSegmentedColormap:
    """Robustness heatmap / Figure2 cells — Okabe-Ito green sequential."""
    rob = COMPOSITE_COLORS["robustness"]
    return _linear_cmap(
        "tfbs_robustness",
        [
            (0.0, "#EDF7F4"),
            (0.35, "#7ECBB5"),
            (0.7, rob),
            (1.0, "#1F4D3A"),
        ],
    )


def status_listed_cmap() -> ListedColormap:
    return ListedColormap(STATUS_COLORS)


# Cached singletons for scripts that expect a module-level cmap object.
CELL_CMAP = rank_cmap()

# ---------------------------------------------------------------------------
# Style
# ---------------------------------------------------------------------------


def apply_style(*, font_scale: float = 1.0) -> None:
    fs = float(font_scale)
    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": ["Helvetica", "Arial", "DejaVu Sans"],
            "axes.unicode_minus": False,
            "axes.linewidth": 0.8,
            "xtick.major.width": 0.6,
            "ytick.major.width": 0.6,
            "font.size": 11 * fs,
            "axes.titlesize": 13 * fs,
            "axes.labelsize": 12 * fs,
            "xtick.labelsize": 10 * fs,
            "ytick.labelsize": 10 * fs,
            "legend.fontsize": 10 * fs,
            "figure.facecolor": UI_COLORS.panel,
            "axes.facecolor": UI_COLORS.panel,
            "text.color": UI_COLORS.text,
            "axes.labelcolor": UI_COLORS.text,
            "xtick.color": UI_COLORS.text,
            "ytick.color": UI_COLORS.text,
        }
    )


def apply_large_style() -> None:
    """Lineplot / violin panels with larger typography."""
    apply_style(font_scale=1.45)


def boxplot_style(*, method_name: str) -> dict[str, object]:
    color = method_color(method_name)
    return {
        "medianprops": {"color": UI_COLORS.ink, "linewidth": 1.4},
        "boxprops": {"facecolor": color, "edgecolor": UI_COLORS.ink, "alpha": 0.75},
        "whiskerprops": {"color": UI_COLORS.ink, "linewidth": 0.9},
        "capprops": {"color": UI_COLORS.ink, "linewidth": 0.9},
        "flierprops": {
            "marker": "o",
            "markersize": 3,
            "markerfacecolor": color,
            "markeredgecolor": UI_COLORS.ink,
            "alpha": 0.55,
        },
    }


# ---------------------------------------------------------------------------
# Palette preview specs (rev2 = active production theme)
# ---------------------------------------------------------------------------

METHOD_ORDER: tuple[str, ...] = (
    "Neph",
    "DNase2TF",
    "RGT-HINT",
    "Footprint-tools",
    "ACCESS-ATAC",
    "Wellington",
    "MILLIPEDE",
    "FLR",
    "TOBIAS",
    "PIQ",
    "CENTIPEDE",
    "BinDNase",
    "ChromBPNet",
    "PRINT / seq2PRINT",
)

COMPOSITE_ORDER: tuple[tuple[str, str], ...] = (
    ("accuracy", "Accuracy"),
    ("robustness", "Robustness"),
    ("scalability", "Scalability"),
    ("integrated_score", "Integrated Score"),
)


@dataclass(frozen=True)
class ThemePalette:
    key: str
    title: str
    subtitle: str
    ink: str
    method_colors: dict[str, str]
    composite_colors: dict[str, str]
    borda_color: str
    complexity_colors: dict[str, str]
    rank_stops: list[tuple[float, str]]
    accuracy_stops: list[tuple[float, str]]
    robustness_stops: list[tuple[float, str]]
    scalability_stops: list[tuple[float, str]]
    integrated_score_stops: list[tuple[float, str]]
    status_colors: tuple[str, str, str] = STATUS_COLORS
    expectation_primary: str = EXPECTATION_PRIMARY
    expectation_secondary: str = EXPECTATION_SECONDARY


def _theme_from_active() -> ThemePalette:
    return ThemePalette(
        key="rev2",
        title="Revised v2 (current default)",
        subtitle="Okabe-Ito family; warm motif-agnostic / cool motif-informed; composite panels fixed blue/green/gold/pink.",
        ink="#1B3A4B",
        method_colors=dict(METHOD_COLORS),
        composite_colors=dict(COMPOSITE_COLORS),
        borda_color=BORDA_BAR_COLOR,
        complexity_colors=dict(COMPLEXITY_COLORS),
        rank_stops=[(0.0, "#F7FBFC"), (0.35, "#B8D4E3"), (0.7, "#4A7C8C"), (1.0, "#1B3A4B")],
        accuracy_stops=[(0.0, "#E8F4FA"), (0.35, "#7EB8D4"), (0.7, COMPOSITE_COLORS["accuracy"]), (1.0, "#003F5C")],
        robustness_stops=[(0.0, "#EDF7F4"), (0.35, "#7ECBB5"), (0.7, COMPOSITE_COLORS["robustness"]), (1.0, "#1F4D3A")],
        scalability_stops=[(0.0, "#FBF6EB"), (0.35, "#E8C07A"), (0.7, COMPOSITE_COLORS["scalability"]), (1.0, "#8B5A00")],
        integrated_score_stops=[(0.0, "#FAEDF4"), (0.35, "#E4A4C4"), (0.7, COMPOSITE_COLORS["integrated_score"]), (1.0, "#7A3D62")],
    )


THEME_PALETTES: dict[str, ThemePalette] = {
    "rev2": _theme_from_active(),
    "teal": ThemePalette(
        key="teal",
        title="Teal Navy Extended (legacy)",
        subtitle="Muted coastal palette — Methods + Composite share one family; good for side-by-side figures.",
        ink=UI_COLORS.ink,
        method_colors={
            "HINT": "#2A9D8F",
            "RGT-HINT": "#2A9D8F",
            "Wellington": "#5B8DB8",
            "DNase2TF": "#6B5CA5",
            "Neph": "#D4695A",
            "TOBIAS": "#DFAF4A",
            "Footprint-tools": "#1D3557",
            "ChromBPNet": "#4A6670",
            "ACCESS-ATAC": "#48B8C4",
            "CENTIPEDE": "#B8577A",
            "MILLIPEDE": "#C97BA5",
            "PIQ": "#A43838",
            "FLR": "#A6761D",
            "BinDNase": "#3D6B4F",
            "PRINT / seq2PRINT": "#0E7490",
        },
        composite_colors={
            "accuracy": "#3D6B8E",
            "robustness": "#3A8F6E",
            "scalability": "#C4652D",
            "integrated_score": "#6E5B8C",
        },
        borda_color="#9A7340",
        complexity_colors={
            "sublinear": "#2A9D8F",
            "linear": "#5B8DB8",
            "quadratic": "#DFAF4A",
            "superquadratic": "#D4695A",
            "unknown": "#ADB5BD",
        },
        rank_stops=[(0.0, "#F4F8FB"), (0.35, "#C5D9E8"), (0.7, "#457B9D"), (1.0, "#1D3557")],
        accuracy_stops=[(0.0, "#EEF3F7"), (0.35, "#A8C4DA"), (0.7, "#3D6B8E"), (1.0, "#1D3557")],
        robustness_stops=[(0.0, "#EDF5F0"), (0.35, "#9FD4B8"), (0.7, "#3A8F6E"), (1.0, "#245041")],
        scalability_stops=[(0.0, "#FBF3EB"), (0.35, "#E8B48A"), (0.7, "#C4652D"), (1.0, "#7A3E12")],
        integrated_score_stops=[(0.0, "#F2EFF5"), (0.35, "#C5B8D4"), (0.7, "#6E5B8C"), (1.0, "#44355F")],
    ),
    "teal_rev": ThemePalette(
        key="teal_rev",
        title="Teal Navy Revised (candidate)",
        subtitle="Cyan-to-teal methods with violet accents; gold Scalability + dark-red Integrated Score for clear composite contrast.",
        ink="#34495E",
        method_colors={
            "HINT": "#155A75",
            "RGT-HINT": "#155A75",
            "Wellington": "#287F8E",
            "DNase2TF": "#3A9D8F",
            "Neph": "#73A57A",
            "TOBIAS": "#B8A15A",
            "Footprint-tools": "#34495E",
            "ChromBPNet": "#496A81",
            "ACCESS-ATAC": "#5DADE2",
            "CENTIPEDE": "#756BB1",
            "MILLIPEDE": "#9B6B9E",
            "PIQ": "#9B59B6",
            "FLR": "#A6761D",
            "BinDNase": "#2E7D4F",
            "PRINT / seq2PRINT": "#8C6D62",
        },
        composite_colors={
            "accuracy": "#1F6F8B",
            "robustness": "#2A9D8F",
            "scalability": "#B58900",
            "integrated_score": "#7B2D3A",
        },
        borda_color="#708090",
        complexity_colors={
            "sublinear": "#2A9D8F",
            "linear": "#5B8DB8",
            "quadratic": "#C9A227",
            "superquadratic": "#B85C38",
            "unknown": "#8A9BA8",
        },
        rank_stops=[(0.0, "#F4F8FB"), (0.35, "#C5D9E8"), (0.7, "#496A81"), (1.0, "#34495E")],
        accuracy_stops=[(0.0, "#EEF5F8"), (0.35, "#9DC4D4"), (0.7, "#1F6F8B"), (1.0, "#0F3A4A")],
        robustness_stops=[(0.0, "#EDF7F4"), (0.35, "#9FD4C4"), (0.7, "#2A9D8F"), (1.0, "#1A5C52")],
        scalability_stops=[(0.0, "#FBF6E8"), (0.35, "#E2C56A"), (0.7, "#B58900"), (1.0, "#6B5200")],
        integrated_score_stops=[(0.0, "#F8F0F1"), (0.35, "#D4A3AA"), (0.7, "#7B2D3A"), (1.0, "#4A1A22")],
        status_colors=("#D9DEE3", "#5B8DB8", "#4C956C"),
        expectation_primary="#2D6A4F",
        expectation_secondary="#C97B3B",
    ),
    "bio": ThemePalette(
        key="bio",
        title="Bioinformatics Blue-Green",
        subtitle="Journal-style cool spectrum (blue / teal / green) with two warm accents for color-blind safety.",
        ink="#1B3A4B",
        method_colors=dict(METHOD_COLORS),
        composite_colors={
            "accuracy": "#006BA6",
            "robustness": "#2A9D8F",
            "scalability": "#E69F00",
            "integrated_score": "#004E64",
        },
        borda_color="#7A9488",
        complexity_colors={
            "sublinear": "#009E73",
            "linear": "#56B4E9",
            "quadratic": "#E69F00",
            "superquadratic": "#D55E00",
            "unknown": "#ADB5BD",
        },
        rank_stops=[(0.0, "#F7FBFC"), (0.35, "#B8D4E3"), (0.7, "#4A7C8C"), (1.0, "#1B3A4B")],
        accuracy_stops=[(0.0, "#E8F4FA"), (0.35, "#7EB8D4"), (0.7, "#006BA6"), (1.0, "#003F5C")],
        robustness_stops=[(0.0, "#EDF7F4"), (0.35, "#7ECBB5"), (0.7, "#2A9D8F"), (1.0, "#1F4D3A")],
        scalability_stops=[(0.0, "#FBF6EB"), (0.35, "#E8C07A"), (0.7, "#E69F00"), (1.0, "#8B5A00")],
        integrated_score_stops=[(0.0, "#E6F2F5"), (0.35, "#7BA8B8"), (0.7, "#004E64"), (1.0, "#002A38")],
    ),
    "ai": ThemePalette(
        key="ai",
        title="AI Gradient (print-friendly)",
        subtitle="Indigo / violet / cyan / emerald gradient family; modern ML look, slightly desaturated for print.",
        ink="#1E1B4B",
        method_colors={
            "HINT": "#0D9488",
            "RGT-HINT": "#0D9488",
            "Wellington": "#0284C7",
            "DNase2TF": "#6366F1",
            "Neph": "#F472B6",
            "TOBIAS": "#FBBF24",
            "Footprint-tools": "#1E1B4B",
            "ChromBPNet": "#475569",
            "ACCESS-ATAC": "#22D3EE",
            "CENTIPEDE": "#A855F7",
            "MILLIPEDE": "#EC4899",
            "PIQ": "#FB7185",
            "FLR": "#D97706",
            "BinDNase": "#15803D",
            "PRINT / seq2PRINT": "#047857",
        },
        composite_colors={
            "accuracy": "#0891B2",
            "robustness": "#2D9D78",
            "scalability": "#D4923A",
            "integrated_score": "#7C6BC4",
        },
        borda_color="#06B6D4",
        complexity_colors={
            "sublinear": "#0D9488",
            "linear": "#6366F1",
            "quadratic": "#FBBF24",
            "superquadratic": "#F472B6",
            "unknown": "#94A3B8",
        },
        rank_stops=[(0.0, "#F0F9FF"), (0.35, "#67E8F9"), (0.7, "#0891B2"), (1.0, "#1E1B4B")],
        accuracy_stops=[(0.0, "#ECFEFF"), (0.35, "#67E8F9"), (0.7, "#0891B2"), (1.0, "#164E63")],
        robustness_stops=[(0.0, "#ECFDF5"), (0.35, "#6EE7B7"), (0.7, "#2D9D78"), (1.0, "#064E3B")],
        scalability_stops=[(0.0, "#FFFBEB"), (0.35, "#FCD34D"), (0.7, "#D4923A"), (1.0, "#92400E")],
        integrated_score_stops=[(0.0, "#F5F3FF"), (0.35, "#C4B5FD"), (0.7, "#7C6BC4"), (1.0, "#4C1D95")],
    ),
}


def _cmap_from_stops(name: str, stops: list[tuple[float, str]]) -> LinearSegmentedColormap:
    return LinearSegmentedColormap.from_list(name, stops)


def _hex_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    r, g, b = (int(h[i : i + 2], 16) / 255.0 for i in (0, 2, 4))
    return 0.299 * r + 0.587 * g + 0.114 * b


def _label_on_swatch(hex_color: str, *, ink: str) -> str:
    return "#FFFFFF" if _hex_luminance(hex_color) < 0.55 else ink


def _draw_swatch_grid(
    ax,
    items: list[tuple[str, str]],
    *,
    ink: str,
    ncol: int,
    swatch_height: float = 0.62,
) -> None:
    n = len(items)
    nrow = max(1, (n + ncol - 1) // ncol)
    ax.set_xlim(0, ncol)
    ax.set_ylim(0, nrow)
    ax.invert_yaxis()
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)

    for i, (label, color) in enumerate(items):
        row, col = divmod(i, ncol)
        x0, y0 = col + 0.04, row + 0.06
        w, h = 0.92, swatch_height
        ax.add_patch(
            FancyBboxPatch(
                (x0, y0),
                w,
                h,
                boxstyle="round,pad=0.015,rounding_size=0.04",
                facecolor=color,
                edgecolor=ink,
                linewidth=0.7,
            )
        )
        txt = _label_on_swatch(color, ink=ink)
        ax.text(
            x0 + w / 2,
            y0 + h * 0.42,
            color.upper(),
            ha="center",
            va="center",
            fontsize=10,
            fontweight="bold",
            color=txt,
            family="monospace",
        )
        ax.text(
            x0 + w / 2,
            y0 + h + 0.08,
            label,
            ha="center",
            va="bottom",
            fontsize=8,
            color=ink,
            wrap=True,
        )


def _draw_cmap_bar(
    ax,
    title: str,
    stops: list[tuple[float, str]],
    *,
    ink: str,
) -> None:
    cmap = _cmap_from_stops(title.replace(" ", "_"), stops)
    gradient = np.linspace(0, 1, 512).reshape(1, -1)
    ax.imshow(gradient, aspect="auto", cmap=cmap, extent=[0, 1, 0, 1])
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.set_xticks([])
    ax.set_yticks([])
    for spine in ax.spines.values():
        spine.set_visible(False)
    ax.set_title(title, loc="left", fontsize=10, fontweight="bold", color=ink, pad=6)
    mid = stops[len(stops) // 2][1]
    for x, hex_code, ha in ((0.0, stops[0][1], "left"), (0.5, mid, "center"), (1.0, stops[-1][1], "right")):
        ax.text(
            x,
            -0.22,
            hex_code.upper(),
            transform=ax.transAxes,
            ha=ha,
            va="top",
            fontsize=8,
            color=ink,
            family="monospace",
        )


def _draw_usage_preview(ax, theme: ThemePalette) -> None:
    ink = theme.ink
    methods = [m for m in METHOD_ORDER if m in theme.method_colors][:5]
    x = np.arange(8)
    ax.set_title("Usage preview — line plot + composite bars", loc="left", fontsize=10, fontweight="bold", color=ink)
    for method in methods:
        color = theme.method_colors[method]
        y = 0.35 + 0.08 * np.sin(x / 1.4 + METHOD_ORDER.index(method)) + 0.02 * METHOD_ORDER.index(method)
        ax.plot(x, y, color=color, linewidth=2.2, marker="o", markersize=4, label=method)
    ax.set_xlim(-0.2, 7.2)
    ax.set_ylim(0.2, 1.05)
    ax.set_xticks([])
    ax.set_yticks([])
    ax.grid(True, axis="y", color=UI_COLORS.grid, linewidth=0.6)
    ax.legend(loc="upper left", fontsize=7, frameon=False, ncol=2)

    bar_ax = ax.inset_axes([0.58, 0.08, 0.38, 0.38])
    labels = [label for _, label in COMPOSITE_ORDER]
    colors = [theme.composite_colors[key] for key, _ in COMPOSITE_ORDER]
    ypos = np.arange(len(labels))
    bar_ax.barh(ypos, [0.72, 0.58, 0.44, 0.86], color=colors, edgecolor=ink, linewidth=0.5)
    bar_ax.set_yticks(ypos)
    bar_ax.set_yticklabels(labels)
    bar_ax.set_xlim(0, 1)
    bar_ax.tick_params(labelsize=7)
    for spine in ("top", "right"):
        bar_ax.spines[spine].set_visible(False)


def export_theme_palette_pdf(theme: ThemePalette, out_path: Path) -> Path:
    """Write a visual palette sheet with hex codes on every swatch."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    apply_style()
    ink = theme.ink

    fig = plt.figure(figsize=(11.69, 16.5), facecolor="white")
    gs = GridSpec(
        6,
        1,
        figure=fig,
        height_ratios=[0.55, 2.35, 1.05, 1.55, 0.95, 1.35],
        hspace=0.55,
        top=0.97,
        bottom=0.03,
        left=0.07,
        right=0.97,
    )

    header = fig.add_subplot(gs[0])
    header.axis("off")
    header.text(0, 0.72, theme.title, fontsize=18, fontweight="bold", color=ink, va="center")
    header.text(0, 0.28, theme.subtitle, fontsize=10, color=UI_COLORS.text_muted, va="center")

    ax_methods = fig.add_subplot(gs[1])
    method_items = [(m, theme.method_colors[m]) for m in METHOD_ORDER if m in theme.method_colors]
    ax_methods.text(
        0,
        1.02,
        "Methods",
        transform=ax_methods.transAxes,
        fontsize=11,
        fontweight="bold",
        color=ink,
        va="bottom",
    )
    _draw_swatch_grid(ax_methods, method_items, ink=ink, ncol=4)

    ax_comp = fig.add_subplot(gs[2])
    comp_items = [(label, theme.composite_colors[key]) for key, label in COMPOSITE_ORDER]
    comp_items.append(("Borda", theme.borda_color))
    ax_comp.text(
        0,
        1.05,
        "Composite dimensions + Borda",
        transform=ax_comp.transAxes,
        fontsize=11,
        fontweight="bold",
        color=ink,
        va="bottom",
    )
    _draw_swatch_grid(ax_comp, comp_items, ink=ink, ncol=5, swatch_height=0.58)

    ax_cmaps = fig.add_subplot(gs[3])
    ax_cmaps.axis("off")
    ax_cmaps.text(0, 1.02, "Continuous colormaps", fontsize=11, fontweight="bold", color=ink, va="bottom")
    cmap_specs = [
        ("Rank / bubble", theme.rank_stops),
        ("Accuracy", theme.accuracy_stops),
        ("Robustness", theme.robustness_stops),
        ("Scalability", theme.scalability_stops),
        ("Integrated Score", theme.integrated_score_stops),
    ]
    inner = ax_cmaps.inset_axes([0, 0, 1, 0.92])
    inner.axis("off")
    for i, (title, stops) in enumerate(cmap_specs):
        sub = inner.inset_axes([0, 1 - (i + 1) / len(cmap_specs), 1, 0.17])
        _draw_cmap_bar(sub, title, stops, ink=ink)

    ax_misc = fig.add_subplot(gs[4])
    misc_items = [
        ("Not started", theme.status_colors[0]),
        ("Running", theme.status_colors[1]),
        ("Done", theme.status_colors[2]),
        ("Primary", theme.expectation_primary),
        ("Secondary", theme.expectation_secondary),
    ]
    misc_items.extend((k.capitalize(), v) for k, v in theme.complexity_colors.items())
    ax_misc.text(
        0,
        1.05,
        "Status / Expectation / Complexity",
        transform=ax_misc.transAxes,
        fontsize=11,
        fontweight="bold",
        color=ink,
        va="bottom",
    )
    _draw_swatch_grid(ax_misc, misc_items, ink=ink, ncol=6, swatch_height=0.55)

    ax_preview = fig.add_subplot(gs[5])
    _draw_usage_preview(ax_preview, theme)

    fig.savefig(out_path, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return out_path


def export_palette_swatch(out_dir: Path) -> Path:
    """Backward-compatible alias: export the active (rev2) palette."""
    return export_theme_palette_pdf(THEME_PALETTES["rev2"], out_dir / "plot_theme_palette.pdf")


def export_all_palette_pdfs(out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for key, suffix in (
        ("rev2", ""),
        ("teal", "_teal"),
        ("teal_rev", "_teal_rev"),
        ("bio", "_bio"),
        ("ai", "_ai"),
    ):
        path = out_dir / f"plot_theme_palette{suffix}.pdf"
        export_theme_palette_pdf(THEME_PALETTES[key], path)
        paths.append(path)
    return paths


if __name__ == "__main__":
    out_dir = Path(__file__).resolve().parent / "out"
    for path in export_all_palette_pdfs(out_dir):
        print(f"Wrote {path}")
