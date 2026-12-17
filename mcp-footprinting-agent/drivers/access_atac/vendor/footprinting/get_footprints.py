import os
import pyranges as pr
import numpy as np
import argparse
import logging
from scipy.stats import false_discovery_control
import warnings

warnings.filterwarnings("ignore")

logging.basicConfig(
    format="%(asctime)s %(levelname)-8s %(message)s",
    level=logging.INFO,
    datefmt="%Y-%m-%d %H:%M:%S",
)


def parse_args():
    parser = argparse.ArgumentParser(
        description="This script generates true labels for TF binding sites based on ChIP-seq peaks",
        formatter_class=argparse.RawTextHelpFormatter,
    )

    # Required parameters
    parser.add_argument("--bw_file", type=str, default=None)
    parser.add_argument("--fdr", type=float, default=0.1)
    parser.add_argument("--out_dir", type=str, default=None)
    parser.add_argument("--out_name", type=str, default=None)
    return parser.parse_args()


def _merge_intervals_max_score(df) -> list[tuple[str, int, int, float]]:
    """Merge overlapping/adjacent intervals per chromosome; score = max -log10(p)."""
    rows: list[tuple[str, int, int, float]] = []
    if df.empty:
        return rows
    for chrom, sub in df.groupby("Chromosome", sort=False):
        sub = sub.sort_values("Start")
        cur_start: int | None = None
        cur_end: int | None = None
        cur_score = 0.0
        for _, row in sub.iterrows():
            start, end, score = int(row.Start), int(row.End), float(row.Value)
            if cur_start is None:
                cur_start, cur_end, cur_score = start, end, score
                continue
            if start <= cur_end:
                cur_end = max(cur_end, end)
                cur_score = max(cur_score, score)
            else:
                rows.append((str(chrom), cur_start, cur_end, cur_score))
                cur_start, cur_end, cur_score = start, end, score
        if cur_start is not None:
            rows.append((str(chrom), cur_start, cur_end, cur_score))
    return rows


def _write_scored_bed(rows: list[tuple[str, int, int, float]], out_path: str) -> None:
    with open(out_path, "w", encoding="utf-8") as fh:
        for chrom, start, end, score in rows:
            fh.write(f"{chrom}\t{start}\t{end}\t.\t{score:.6g}\t.\n")


def main():
    args = parse_args()

    grs = pr.read_bigwig(args.bw_file)

    logging.info(f"Filtering footprints by FDR: {args.fdr}")

    # grs.pvalue = 10 ** (-grs.Value)
    
    # grs.fdr = false_discovery_control(grs.pvalue, method="bh")
    threshold = -np.log10(args.fdr)
    grs = grs[grs.Value > threshold]
    rows = _merge_intervals_max_score(grs.df)

    logging.info(f"Total of {len(rows)} footprints")
    out_bed = os.path.join(args.out_dir, f"{args.out_name}.bed")
    _write_scored_bed(rows, out_bed)

    logging.info(f"Done!")


if __name__ == "__main__":
    main()
