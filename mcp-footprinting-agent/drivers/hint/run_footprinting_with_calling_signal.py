#!/usr/bin/env python3
"""
Run ``rgt-hint footprinting`` once and tee HMM input signal to ``*_calling_signal.wig``.

Uses runtime monkey-patches (``calling_signal_tee``); does not modify installed RGT files.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path


def _load_tee_module():
    tee_path = Path(__file__).resolve().with_name("calling_signal_tee.py")
    spec = importlib.util.spec_from_file_location("calling_signal_tee", tee_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {tee_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_footprinting_argv(args: argparse.Namespace) -> list[str]:
    """Argv for ``footprinting_args`` only (no ``rgt-hint footprinting`` subcommand token)."""
    argv = [
        str(args.bam),
        str(args.peaks),
        "--output-location",
        str(args.output_location),
        "--output-prefix",
        str(args.output_prefix),
        f"--organism={args.organism}",
    ]
    assay = args.assay.upper()
    if assay == "ATAC":
        argv.append("--atac-seq")
    else:
        argv.append("--dnase-seq")
    if args.bias_correction and assay == "DNASE":
        argv.append("--bias-correction")
    if args.paired_end:
        argv.append("--paired-end")
    return argv


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="HINT footprinting + in-run calling_signal tee")
    p.add_argument("--bam", required=True)
    p.add_argument("--peaks", required=True)
    p.add_argument("--output-location", required=True)
    p.add_argument("--output-prefix", required=True)
    p.add_argument("--output-wig", required=True, help="Path for fixedStep calling_signal wig")
    p.add_argument("--assay", choices=("DNase", "ATAC", "dnase", "atac"), required=True)
    p.add_argument("--organism", default="hg38")
    p.add_argument("--bias-correction", action="store_true", default=False)
    p.add_argument("--paired-end", action="store_true", default=False)
    ns = p.parse_args(argv)

    from rgt.HINT.Footprinting import footprinting_args, footprinting_run

    fp_parser = argparse.ArgumentParser(add_help=False)
    footprinting_args(fp_parser)
    fp_args = fp_parser.parse_args(_build_footprinting_argv(ns))

    tee = _load_tee_module()
    wig = Path(ns.output_wig)
    recorder = tee.install_calling_signal_tee(
        wig,
        assay=ns.assay,
        paired_end=bool(ns.paired_end),
    )
    try:
        footprinting_run(fp_args)
    finally:
        tee.uninstall_calling_signal_tee()

    if not wig.is_file() or wig.stat().st_size == 0:
        print(f"calling_signal tee produced empty wig: {wig}", file=sys.stderr)
        return 1

    tee.write_tee_meta(
        wig,
        scalar=recorder.scalar or "unknown",
        assay=ns.assay,
        bias_correction=bool(ns.bias_correction),
        paired_end=bool(ns.paired_end),
        organism=ns.organism,
    )
    print(recorder.scalar or "ok", file=sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
