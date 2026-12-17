#!/usr/bin/env python3
"""Lift summary-statistics coordinates onto the enrichment genome.

Every original column is kept. Only the chromosome and position cells of
mapped rows change. Rows that do not map are dropped. If an odds-ratio
column is present and no beta column is, ``beta`` = log(OR) is appended
so both the original OR and a signed effect remain. If most rows fail,
the script exits before the enrichment step.
"""

from __future__ import annotations

import argparse
import gzip
import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def _open_text(path: Path):
    if path.name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open(encoding="utf-8", errors="replace")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sumstats", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--chain", required=True, type=Path)
    parser.add_argument("--chrom-col", required=True)
    parser.add_argument("--pos-col", required=True)
    args = parser.parse_args()
    if not args.chain.is_file():
        sys.stderr.write(f"[lift] chain not found: {args.chain}\n")
        return 2
    if shutil.which("liftOver") is None:
        sys.stderr.write("[lift] liftOver is not on PATH; cannot convert this file\n")
        return 2

    with tempfile.TemporaryDirectory(prefix="lift_sumstats_") as tmp:
        work = Path(tmp)
        src_bed = work / "in.bed"
        lifted = work / "lifted.bed"
        unmapped = work / "unmapped.bed"
        kept_ids: dict[int, tuple[str, str]] = {}
        n_in = 0
        with _open_text(args.sumstats) as fh, src_bed.open("w", encoding="utf-8") as bed:
            header = fh.readline().rstrip("\n").split("\t")
            if args.chrom_col not in header or args.pos_col not in header:
                sys.stderr.write(
                    f"[lift] missing {args.chrom_col} or {args.pos_col} in {header[:12]}\n")
                return 2
            ic, ip = header.index(args.chrom_col), header.index(args.pos_col)
            for line_no, line in enumerate(fh, start=1):
                parts = line.rstrip("\n").split("\t")
                if max(ic, ip) >= len(parts):
                    continue
                chrom = parts[ic].strip()
                if chrom and not chrom.lower().startswith("chr"):
                    chrom = "chr" + chrom
                try:
                    pos = int(float(parts[ip]))
                except ValueError:
                    continue
                if pos < 1:
                    continue
                n_in += 1
                bed.write(f"{chrom}\t{pos - 1}\t{pos}\t{line_no}\n")
        if n_in == 0:
            sys.stderr.write("[lift] no rows with a chromosome and position\n")
            return 2
        proc = subprocess.run(
            ["liftOver", str(src_bed), str(args.chain), str(lifted), str(unmapped)],
            capture_output=True, text=True,
        )
        if proc.returncode != 0 or not lifted.is_file():
            sys.stderr.write(f"[lift] liftOver failed: {(proc.stderr or '')}\n")
            return 2
        with lifted.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.rstrip("\n").split("\t")
                if len(parts) < 4:
                    continue
                kept_ids[int(parts[3])] = (parts[0], parts[2])
        if len(kept_ids) / n_in < 0.5:
            sys.stderr.write(
                f"[lift] only {len(kept_ids)}/{n_in} rows mapped; "
                "refusing to continue with a mostly unmapped file\n")
            return 3
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with _open_text(args.sumstats) as src, gzip.open(args.out, "wt", encoding="utf-8") as out:
            header = src.readline().rstrip("\n").split("\t")
            ic, ip = header.index(args.chrom_col), header.index(args.pos_col)
            folded = {name.strip().lower() for name in header}
            or_idx = next((i for i, name in enumerate(header)
                           if name.strip().lower() in {"or", "odds_ratio", "hm_odds_ratio"}), None)
            add_beta = or_idx is not None and not ({"beta", "hm_beta"} & folded)
            out_header = header + (["beta"] if add_beta else [])
            out.write("\t".join(out_header) + "\n")
            for line_no, line in enumerate(src, start=1):
                mapped = kept_ids.get(line_no)
                if mapped is None:
                    continue
                parts = line.rstrip("\n").split("\t")
                parts[ic], parts[ip] = mapped
                if add_beta:
                    beta = ""
                    if or_idx < len(parts):
                        try:
                            odds = float(parts[or_idx])
                        except ValueError:
                            odds = 0.0
                        if odds > 0 and math.isfinite(odds):
                            beta = repr(math.log(odds))
                    parts.append(beta)
                out.write("\t".join(parts) + "\n")
        sys.stderr.write(f"[lift] wrote {len(kept_ids)}/{n_in} rows to {args.out}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
