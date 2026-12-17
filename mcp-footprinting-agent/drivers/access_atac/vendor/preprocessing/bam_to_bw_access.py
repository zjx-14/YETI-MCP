from utils import get_chrom_size_from_bam
import subprocess as sp
import logging
import pyranges as pr
import pysam
import argparse
import numpy as np
import os
import warnings

warnings.filterwarnings("ignore")


logging.basicConfig(
    format="%(asctime)s %(levelname)-8s %(message)s",
    level=logging.INFO,
    datefmt="%Y-%m-%d %H:%M:%S",
)


def parse_args():
    parser = argparse.ArgumentParser(
        description="This script estimates bias for Ddd1 based on naked DNA library",
        formatter_class=argparse.RawTextHelpFormatter,
    )

    # Required parameters
    parser.add_argument("--bam_file", type=str,
                        default=None, help="input BAM file")
    parser.add_argument(
        "--peak_file",
        type=str,
        default=None,
        help=(
            "BED file containing genomic regions for generating signal. \n"
            "If none, will use the whole genome as input regions. \n"
            "Default: None"
        ),
    )
    parser.add_argument("--extend_size", type=int, default=0)
    parser.add_argument(
        "--min_coverage",
        type=int,
        default=10,
        help="Minimum coverage when estimating edit fraction. Default: 10",
    )
    parser.add_argument(
        "--chrom_size_file",
        type=str,
        default=None,
        help="File including chromosome size. Default: None",
    )
    parser.add_argument("--out_type", type=str, default="fraction")
    parser.add_argument(
        "--out_dir",
        type=str,
        default=None,
        help=(
            "If specified all output files will be written to that directory. \n"
            "Default: the current working directory"
        ),
    )
    parser.add_argument(
        "--ref_fasta",
        type=str,
        default=None,
        help="Reference FASTA for reads without MD tag (e.g. synthetic pseudobulk BAM).",
    )
    parser.add_argument(
        "--out_name",
        type=str,
        default=None,
        help=("Names for output file. Default: output"),
    )

    return parser.parse_args()


def get_edit_count(
    bam: pysam.Samfile = None,
    chrom: str = None,
    start: int = None,
    end: int = None,
    extend_size: int = 0,
    ref_fasta: pysam.FastaFile | None = None,
) -> np.array:
    """
    Get Ddda editing counts for each position in a genomic region

    Parameters
    ----------
    chrom : str
        Chromosome name
    start : int
        Start position
    end : int
        End position
    bam : pysam.Samfile
        BAM file
    """

    signal = np.zeros(shape=(end - start))

    for read in bam.fetch(reference=chrom, start=start, end=end):
        if read.is_unmapped or read.query_sequence is None:
            continue
        if read.reference_start is None or read.reference_end is None:
            continue
        try:
            refer_seq = read.get_reference_sequence().upper()
        except (ValueError, TypeError):
            if ref_fasta is None:
                continue
            try:
                refer_seq = str(
                    ref_fasta.fetch(chrom, read.reference_start, read.reference_end)
                ).upper()
            except Exception:
                continue
        query_seq = read.query_sequence.upper()

        # we only look at reads with substitution
        if len(refer_seq) != len(query_seq):
            continue

        for i in range(len(refer_seq)):
            edit_site = read.reference_start + i

            # C -> T at forward strand
            if refer_seq[i] == "C" and query_seq[i] == "T":
                if start <= edit_site < end:
                    if extend_size > 0:
                        _start = max(0, edit_site - start - extend_size)
                        _end = min(edit_site - start + extend_size, end)
                        signal[_start: _end] += 1
                    else:
                        signal[edit_site - start] += 1

            # C -> T at reverse strand
            elif refer_seq[i] == "G" and query_seq[i] == "A":
                if start <= edit_site < end:
                    if extend_size > 0:
                        _start = max(0, edit_site - start - extend_size)
                        _end = min(edit_site - start + extend_size, end)
                        signal[_start: _end] += 1
                    else:
                        signal[edit_site - start] += 1

    return signal


def output_count(bam, grs, extend_size, chrom_size_file, out_dir, out_name, ref_fasta=None):
    wig_filename = os.path.join(out_dir, "{}.wig".format(out_name))
    bw_filename = os.path.join(out_dir, "{}.bw".format(out_name))

    with open(wig_filename, "w") as f:
        for chrom, start, end in zip(grs.Chromosome, grs.Start, grs.End):
            signal = get_edit_count(
                bam=bam, chrom=chrom, start=start, end=end, extend_size=extend_size,
                ref_fasta=ref_fasta,
            )

            f.write(f"fixedStep chrom={chrom} start={start+1} step=1\n")
            f.write("\n".join(str(e) for e in signal))
            f.write("\n")

    logging.info("Conveting wig to bigwig!")
    ret = sp.run(["wigToBigWig", wig_filename, chrom_size_file, bw_filename])
    if ret.returncode != 0:
        raise RuntimeError(f"wigToBigWig failed for {bw_filename} (exit {ret.returncode})")
    os.remove(wig_filename)


def output_fraction(bam, grs, min_coverage, chrom_size_file, out_dir, out_name, ref_fasta=None):
    wig_filename = os.path.join(out_dir, "{}.wig".format(out_name))
    bw_filename = os.path.join(out_dir, "{}.bw".format(out_name))

    with open(wig_filename, "w") as f:
        for chrom, start, end in zip(grs.Chromosome, grs.Start, grs.End):
            # get coverage
            # count_coverage returns a tuple of lists (A, C, G, T coverage lists),
            # so we sum them to get total coverage per position
            coverage = [
                sum(base_coverage)
                for base_coverage in zip(
                    *bam.count_coverage(chrom, start, end, quality_threshold=0)
                )
            ]
            coverage = np.array(coverage)
            coverage[np.isnan(coverage)] = 0

            # remove low coverage nucleotide
            coverage[coverage < min_coverage] = 0

            # get edit counts
            edit_count = get_edit_count(
                bam=bam, chrom=chrom, start=start, end=end,
                ref_fasta=ref_fasta,
            )

            # compute edit fraction
            edit_fraction = np.divide(
                edit_count,
                coverage,
                out=np.zeros_like(edit_count),
                where=coverage != 0,
            )

            # make sure there are no NAN and INF values in the results
            assert not np.isnan(edit_fraction).any(), "Find NAN values"
            assert not np.isinf(edit_fraction).any(), "Find INF values"

            f.write(f"fixedStep chrom={chrom} start={start+1} step=1\n")
            f.write("\n".join(str(e) for e in edit_fraction))
            f.write("\n")

    logging.info("Conveting wig to bigwig!")
    ret = sp.run(["wigToBigWig", wig_filename, chrom_size_file, bw_filename])
    if ret.returncode != 0:
        raise RuntimeError(f"wigToBigWig failed for {bw_filename} (exit {ret.returncode})")
    os.remove(wig_filename)


def main():
    args = parse_args()

    bam = pysam.Samfile(args.bam_file, "rb")
    ref_fasta = pysam.FastaFile(args.ref_fasta) if args.ref_fasta else None

    if args.peak_file:
        logging.info(f"Loading genomic regions from {args.peak_file}")
        grs = pr.read_bed(args.peak_file)
        grs = grs.merge()
    else:
        logging.info(f"Using whole genome")
        grs = get_chrom_size_from_bam(bam=bam)

    logging.info(f"Total of {len(grs)} regions")

    # if output type is count, then compute the raw edit count for each position
    if args.out_type == "count":
        output_count(
            bam=bam,
            grs=grs,
            extend_size=args.extend_size,
            chrom_size_file=args.chrom_size_file,
            out_dir=args.out_dir,
            out_name=args.out_name,
            ref_fasta=ref_fasta,
        )
    elif args.out_type == "fraction":
        output_fraction(
            bam=bam,
            grs=grs,
            min_coverage=args.min_coverage,
            chrom_size_file=args.chrom_size_file,
            out_dir=args.out_dir,
            out_name=args.out_name,
            ref_fasta=ref_fasta,
        )

    if ref_fasta is not None:
        ref_fasta.close()

    logging.info("Done!")


if __name__ == "__main__":
    main()
