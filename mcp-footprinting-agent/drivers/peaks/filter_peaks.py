#!/usr/bin/env python3
"""Filter / subset / resize a peak file. Pure stdlib so it runs in any image.

Used two ways:

  * as the `peaks` stage's filter step, to clean a freshly called narrowPeak
  * by callers that want a smaller or tidier region set, notably scPrinter's
    toy mode (see --max-regions)

Order matters and is fixed: chromosome allow-list -> blacklist -> width bounds
-> resize -> rank/top-N -> max-regions. Resizing happens BEFORE ranking so a
--min-width bound applies to the peaks as called, not to the resized windows.

narrowPeak columns (0-based): 0 chrom, 1 start, 2 end, 3 name, 4 score,
5 strand, 6 signalValue, 7 pValue, 8 qValue, 9 summit offset from start.
"""

from __future__ import annotations

import argparse
import gzip
import sys
from pathlib import Path

# Primary assembly only: drops chrM (no footprints worth calling, huge depth) and
# the _random / _alt / chrUn contigs that most reference bundles lack entries for.
DEFAULT_CHROMS = [f"chr{c}" for c in list(range(1, 23)) + ["X", "Y"]]


def _open(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open(encoding="utf-8", errors="replace")


def read_peaks(path: Path) -> list[list[str]]:
    rows: list[list[str]] = []
    with _open(path) as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            f = line.rstrip("\n").split("\t")
            if len(f) < 3:
                continue
            try:
                if int(f[2]) <= int(f[1]):
                    continue
            except ValueError:
                continue
            rows.append(f)
    return rows


def load_blacklist(path: Path) -> dict[str, list[tuple[int, int]]]:
    bl: dict[str, list[tuple[int, int]]] = {}
    for f in read_peaks(path):
        bl.setdefault(f[0], []).append((int(f[1]), int(f[2])))
    for c in bl:
        bl[c].sort()
    return bl


def overlaps_blacklist(bl: dict[str, list[tuple[int, int]]], chrom: str, s: int, e: int) -> bool:
    for bs, be in bl.get(chrom, ()):
        if bs >= e:
            break
        if be > s:
            return True
    return False


def peak_score(f: list[str]) -> float:
    """signalValue (col 7) if present, else the BED score column."""
    for idx in (6, 4):
        if len(f) > idx:
            try:
                return float(f[idx])
            except ValueError:
                continue
    return 0.0


def resize(f: list[str], width: int) -> list[str]:
    """Fixed-width window centred on the summit when known, else the midpoint."""
    start, end = int(f[1]), int(f[2])
    if len(f) > 9:
        try:
            centre = start + int(f[9])
        except ValueError:
            centre = (start + end) // 2
    else:
        centre = (start + end) // 2
    half = width // 2
    new_start = max(0, centre - half)
    g = list(f)
    g[1], g[2] = str(new_start), str(new_start + width)
    return g


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--in-peaks", required=True, type=Path)
    p.add_argument("--out-peaks", required=True, type=Path)
    p.add_argument("--blacklist", default="", help="BED of regions to drop peaks overlapping")
    p.add_argument("--chroms", default="",
                   help="comma list to keep; 'all' disables the filter (default: primary assembly)")
    p.add_argument("--min-width", type=int, default=0)
    p.add_argument("--max-width", type=int, default=0)
    p.add_argument("--resize", type=int, default=0,
                   help="rewrite every peak to this fixed width around its summit")
    p.add_argument("--top-n", type=int, default=0, help="keep the N highest-scoring peaks")
    p.add_argument("--max-regions", type=int, default=0,
                   help="hard cap after all other filters — the scPrinter toy-mode switch")
    p.add_argument("--sort-by-score", action="store_true",
                   help="emit in descending score order instead of coordinate order")
    a = p.parse_args()

    for name in ("blacklist", "chroms"):          # unsubstituted {placeholder} = unset
        if getattr(a, name).startswith("{"):
            setattr(a, name, "")

    rows = read_peaks(a.in_peaks)
    n_in = len(rows)
    if n_in == 0:
        sys.stderr.write(f"[filter-peaks] ERROR: no usable rows in {a.in_peaks}\n")
        return 1
    stages: list[tuple[str, int]] = [("input", n_in)]

    if a.chroms.strip().lower() != "all":
        keep = set(x.strip() for x in a.chroms.split(",") if x.strip()) or set(DEFAULT_CHROMS)
        rows = [f for f in rows if f[0] in keep]
        stages.append(("chrom filter", len(rows)))

    if a.blacklist:
        bl_path = Path(a.blacklist)
        if not bl_path.is_file():
            sys.stderr.write(f"[filter-peaks] ERROR: blacklist not found: {bl_path}\n")
            return 1
        bl = load_blacklist(bl_path)
        rows = [f for f in rows if not overlaps_blacklist(bl, f[0], int(f[1]), int(f[2]))]
        stages.append(("blacklist", len(rows)))

    if a.min_width or a.max_width:
        lo, hi = a.min_width, (a.max_width or 1 << 62)
        rows = [f for f in rows if lo <= (int(f[2]) - int(f[1])) <= hi]
        stages.append((f"width [{lo},{a.max_width or 'inf'}]", len(rows)))

    if a.resize:
        rows = [resize(f, a.resize) for f in rows]
        stages.append((f"resize to {a.resize}bp", len(rows)))

    if a.top_n or a.max_regions or a.sort_by_score:
        rows.sort(key=peak_score, reverse=True)
        if a.top_n:
            rows = rows[: a.top_n]
            stages.append((f"top {a.top_n} by score", len(rows)))
        if a.max_regions:
            rows = rows[: a.max_regions]
            stages.append((f"max-regions {a.max_regions}", len(rows)))

    if not a.sort_by_score:
        rows.sort(key=lambda f: (f[0], int(f[1]), int(f[2])))

    a.out_peaks.parent.mkdir(parents=True, exist_ok=True)
    with a.out_peaks.open("w", encoding="utf-8") as fh:
        for f in rows:
            fh.write("\t".join(f) + "\n")

    sys.stderr.write("[filter-peaks] " + " -> ".join(f"{k}: {v}" for k, v in stages) + "\n")
    sys.stderr.write(f"[filter-peaks] wrote {len(rows)} peaks -> {a.out_peaks}\n")
    if not rows:
        sys.stderr.write("[filter-peaks] ERROR: every peak was filtered out\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
