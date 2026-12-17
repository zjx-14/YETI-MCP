#!/usr/bin/env python3
"""Merge baselineLD annot with one or more custom footprint columns."""

from __future__ import annotations

import argparse
from pathlib import Path


def merge_baseline_custom_multi(
    baseline_gz: Path,
    customs: list[tuple[Path, str]],
    out_annot: Path,
) -> None:
    import pandas as pd

    if not customs:
        raise ValueError("at least one custom annotation required")
    merged = pd.read_csv(baseline_gz, sep="\t", compression="gzip")
    for custom_gz, custom_col in customs:
        custom = pd.read_csv(custom_gz, sep="\t", compression="gzip")
        if "ANNOT" not in custom.columns:
            raise ValueError(f"custom annot missing ANNOT column: {custom_gz}")
        if custom_col in merged.columns:
            raise ValueError(f"duplicate custom column name: {custom_col}")
        tmp = custom[["SNP", "ANNOT"]].rename(columns={"ANNOT": custom_col})
        merged = merged.merge(tmp, on="SNP", how="left")
        merged[custom_col] = merged[custom_col].fillna(0).astype(int)
    merged = merged.fillna(0)
    out_annot.parent.mkdir(parents=True, exist_ok=True)
    merged.to_csv(out_annot, sep="\t", index=False)


def merge_baseline_custom(
    baseline_gz: Path,
    custom_gz: Path,
    custom_col: str,
    out_annot: Path,
) -> None:
    merge_baseline_custom_multi(baseline_gz, [(custom_gz, custom_col)], out_annot)


def _parse_custom_pair(text: str) -> tuple[Path, str]:
    if ":" not in text:
        raise ValueError(f"--custom-pair must be PATH:COL, got {text!r}")
    path_s, col = text.rsplit(":", 1)
    if not path_s or not col:
        raise ValueError(f"--custom-pair must be PATH:COL, got {text!r}")
    return Path(path_s), col


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--baseline", type=Path, required=True)
    ap.add_argument("--custom", type=Path, default=None)
    ap.add_argument("--custom-col", default="")
    ap.add_argument(
        "--custom-pair",
        action="append",
        default=[],
        metavar="PATH:COL",
        help="Repeat for multi-CT merge (custom.gz:column_name)",
    )
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    pairs: list[tuple[Path, str]] = [_parse_custom_pair(p) for p in args.custom_pair]
    if args.custom is not None:
        if not args.custom_col:
            ap.error("--custom-col required with --custom")
        pairs.insert(0, (args.custom, args.custom_col))
    if not pairs:
        ap.error("provide --custom + --custom-col or one or more --custom-pair")
    merge_baseline_custom_multi(args.baseline, pairs, args.out)
    print(f"Wrote {args.out}")


if __name__ == "__main__":
    main()
