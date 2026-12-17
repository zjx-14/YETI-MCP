#!/usr/bin/env python3
"""FLR per-motif prep CLI (runs in biotools; needs pysam + numpy).

Thin wrapper: constructs an FlrRunEnv from CLI args and calls
prepare_flr_motif_workspace (flr_one_motif.py) to build the work-dir tables
(tf_bed.tsv, peakbed.tsv, cuts.tsv, motif_meta.tsv, fasta.fa, padlen.txt) that
the R fit step (flr_mixture_fit.R) consumes.

Usage:
  flr_prep_cli.py --bam BAM --peak PEAKS --ref REF_FASTA --fimo FIMO_TSV --work DIR \
                  [--assay DNase] [--atac-shift 0] [--padlen 25] [--max-motif-sites 0] \
                  [--chrom-allow FILE] [--filter-to-bam-chroms 0|1] \
                  [--chip-bed BED] [--train-peaks dhs|chip]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from run_env import FlrRunEnv
from flr_one_motif import prepare_flr_motif_workspace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_lib"))
from assay_shift import AssayUnresolved, cut_offsets, is_tn5, normalize_assay  # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--bam", required=True)
    p.add_argument("--peak", required=True)
    p.add_argument("--ref", required=True)
    p.add_argument("--fimo", required=True)
    p.add_argument("--work", required=True)
    p.add_argument("--assay", default=None)
    p.add_argument("--atac-shift", default="0",
                   help="legacy single-offset fallback when plus/minus unset")
    p.add_argument("--padlen", default="25")
    p.add_argument("--max-motif-sites", default="0")
    p.add_argument("--chrom-allow", default="")
    p.add_argument("--filter-to-bam-chroms", default="0")
    p.add_argument("--chip-bed", default="",
                   help="optional ChIP BED (col4=TF) when --train-peaks chip")
    p.add_argument("--train-peaks", default="dhs",
                   help="dhs (default) or chip — mixture Pos_Ind/Neg_Ind labels")
    p.add_argument("--candidate-filter", default="dhs",
                   help="dhs = overlap sample peaks before the site cap; none = genome-wide")
    a = p.parse_args()
    if not str(a.assay or "").strip():
        sys.stderr.write("[flr-prep] ERROR: assay is unresolved. DNASE was not assumed.\n")
        return 2
    try:
        plus, minus = cut_offsets(a.assay)
    except AssayUnresolved as exc:
        sys.stderr.write(f"[flr-prep] ERROR: {exc}\n")
        return 2

    # Pipeline flr_one_motif only applies Tn5 shifts when flr_assay == "ATAC"
    # and uses +4/-5 on 1-based cut coordinates. Map MCP assay tokens accordingly.
    if is_tn5(a.assay) or normalize_assay(a.assay) in ("PRESHIFT45", "PRESHIFT44"):
        flr_assay = "ATAC"
        # Prefer assay_shift offsets; PRESHIFT* already folded into (0,0)/(0,-1).
        # Convert MCP 5'-base offsets (4,-4) to FLR's 1-based +4/-5 pair used upstream.
        if normalize_assay(a.assay) in ("ATAC", "SCATAC", "DEAMINASE"):
            plus_s, minus_s = "4", "-5"
        else:
            plus_s, minus_s = str(plus), str(minus)
    else:
        flr_assay = "DNase"
        plus_s, minus_s = "", ""

    env = FlrRunEnv(
        bam=a.bam, peak=a.peak, ref=a.ref, outdir=str(Path(a.work).parent),
        fimo_in_abs=a.fimo, chrom_allow=a.chrom_allow,
        flr_filter_to_bam_chroms=a.filter_to_bam_chroms,
        flr_padlen=a.padlen, flr_max_motif_sites=a.max_motif_sites,
        flr_components="2", flr_background="Seq", flr_fixed_bg="T",
        flr_assay=flr_assay, flr_atac_shift=a.atac_shift,
        flr_atac_shift_plus=plus_s, flr_atac_shift_minus=minus_s,
        flr_chip_bed=a.chip_bed, flr_train_peaks=a.train_peaks,
        flr_candidate_filter=a.candidate_filter,
        flr_root_in_image="", flr_sif="", rscript_bin="", flr_r_pipeline="",
        vendor_dir="", metrics_dir="", motif_metrics_tsv="", motif_metrics_lock="",
        failed_motifs_tsv="", failed_motifs_lock="", flr_extra_bind="",
        flr_archive_motif_work="0", flr_mixturemodel_r="", flr_seqbias_txt="",
        flr_rebuild_pl="",
    )
    rc = prepare_flr_motif_workspace(env, Path(a.fimo), Path(a.work))
    if rc != 0:
        reason = Path(a.work) / "flr_failure_reason.txt"
        if reason.is_file():
            sys.stderr.write(reason.read_text(errors="replace") + "\n")
    return rc


if __name__ == "__main__":
    sys.exit(main())
