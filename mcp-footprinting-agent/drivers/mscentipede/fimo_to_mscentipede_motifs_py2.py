# -*- coding: utf-8 -*-
"""Convert MEME FIMO TSV to msCentipede gzipped motif instances (Python 2.7, in-SIF)."""

from __future__ import print_function

import argparse
import codecs
import gzip
import sys


def open_input(path):
    if path.endswith(".gz"):
        return gzip.open(path, "rb"), True
    return codecs.open(path, "r", encoding="utf-8"), False


def iter_fimo_rows(fp, is_binary):
    for raw in fp:
        if is_binary:
            line = raw.decode("utf-8").strip()
        else:
            line = raw.strip()
        if not line or line.startswith("#"):
            continue
        yield line.split("\t")


def fimo_rows_to_mscentipede(rows, motif_id_filter=None):
    header = None
    col_idx = None
    mid_i = None

    for parts in rows:
        if header is None:
            header = [c.strip().lower() for c in parts]
            need = ("sequence_name", "start", "stop", "strand", "score")
            col_idx = dict((n, header.index(n)) for n in need if n in header)
            if len(col_idx) != len(need):
                sys.exit(
                    "FIMO header must contain columns: sequence_name, start, stop, strand, score. "
                    "Got: {0!r}".format(header)
                )
            mid_i = header.index("motif_id") if "motif_id" in header else None
            continue

        if mid_i is not None and motif_id_filter is not None:
            if parts[mid_i] != motif_id_filter:
                continue

        chrom = parts[col_idx["sequence_name"]]
        fimo_start = int(parts[col_idx["start"]])
        fimo_stop = int(parts[col_idx["stop"]])
        strand = parts[col_idx["strand"]]
        score = parts[col_idx["score"]]

        if strand not in ("+", "-"):
            sys.exit("Unexpected strand {0!r} (expected + or -)".format(strand))

        start0 = fimo_start - 1
        stop_excl = fimo_stop
        if stop_excl <= start0:
            sys.exit(
                "Invalid interval after conversion: {0} {1} {2} {3}".format(
                    chrom, fimo_start, fimo_stop, strand
                )
            )

        yield u"{0}\t{1}\t{2}\t{3}\t{4}\n".format(chrom, start0, stop_excl, strand, score)


def load_chrom_allowlist(path):
    s = set()
    with codecs.open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            c = line.strip()
            if c:
                s.add(c)
    return s


def main():
    p = argparse.ArgumentParser(description="FIMO TSV to msCentipede motif .txt.gz (Py2)")
    p.add_argument("-i", "--input", required=True, help="fimo.tsv or fimo.tsv.gz")
    p.add_argument("-o", "--output", required=True, help="output .txt.gz for call_binding.py")
    p.add_argument(
        "--motif-id",
        default=None,
        help="If set, keep only rows where motif_id matches (multi-motif FIMO)",
    )
    p.add_argument(
        "--keep-chroms",
        metavar="FILE",
        default=None,
        help="Optional file: one reference name per line; filter sequence_name to this set",
    )
    args = p.parse_args()

    allow = None
    if args.keep_chroms:
        allow = load_chrom_allowlist(args.keep_chroms)
        if not allow:
            print("Warning: --keep-chroms file is empty; no sites will pass.", file=sys.stderr)

    msc_header = u"Chr\tStart\tStop\tStrand\tPwmScore\n"

    n_out = 0
    fin, is_bin = open_input(args.input)
    try:
        rows = iter_fimo_rows(fin, is_bin)
        fout = gzip.open(args.output, "wb")
        try:
            fout.write(msc_header.encode("utf-8"))
            for line in fimo_rows_to_mscentipede(rows, motif_id_filter=args.motif_id):
                if allow is not None:
                    chrom = line.split("\t", 1)[0]
                    if chrom not in allow:
                        continue
                fout.write(line.encode("utf-8"))
                n_out += 1
        finally:
            fout.close()
    finally:
        fin.close()

    if n_out == 0:
        print("Warning: no motif rows written.", file=sys.stderr)


if __name__ == "__main__":
    main()
