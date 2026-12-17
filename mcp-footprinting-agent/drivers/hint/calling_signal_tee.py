"""
Runtime tee of HINT footprinting signal into a wig (no RGT source edits).

Monkey-patches ``GenomicSignal`` / ``GaussianHMM.predict`` only for the duration of
``footprinting_run`` so recorded values are the same arrays returned to the HMM.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_PATCH_STATE: dict[str, Any] = {}


def _write_fixed_step(out, chrom: str, start_0: int, values) -> None:
    import numpy as np

    out.write(f"fixedStep chrom={chrom} start={start_0 + 1} step=1\n")
    out.write("\n".join(str(float(x)) for x in np.nan_to_num(values)) + "\n")


class CallingSignalRecorder:
    def __init__(self, wig_path: Path) -> None:
        self.wig_path = wig_path
        self.scalar = ""
        self._fh = None

    def open(self) -> None:
        self.wig_path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.wig_path.open("w", encoding="utf-8")

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    def record(self, chrom: str, start_0: int, values, scalar: str) -> None:
        if self._fh is None:
            self.open()
        _write_fixed_step(self._fh, chrom, start_0, values)
        self.scalar = scalar


def install_calling_signal_tee(
    wig_path: Path,
    *,
    assay: str,
    paired_end: bool,
) -> CallingSignalRecorder:
    """Patch RGT in-process; call ``uninstall_calling_signal_tee`` after footprinting."""
    if _PATCH_STATE:
        raise RuntimeError("calling_signal_tee already installed")

    from hmmlearn.hmm import GaussianHMM
    from rgt.GenomicRegionSet import GenomicRegionSet
    from rgt.HINT import Footprinting as FP
    from rgt.HINT import signalProcessing as sp

    recorder = CallingSignalRecorder(wig_path)
    assay_u = assay.upper()
    ctx: dict[str, Any] = {"chrom": None, "start": None}

    orig_get_signal = sp.GenomicSignal.get_signal
    orig_get_signal_atac = sp.GenomicSignal.get_signal_atac
    orig_atac_seq = FP.atac_seq
    orig_grs_iter = GenomicRegionSet.__iter__
    orig_predict = GaussianHMM.predict

    def patched_get_signal(self, ref, start, end, *args, **kwargs):
        dnase_norm, dnase_slope = orig_get_signal(self, ref, start, end, *args, **kwargs)
        if assay_u == "DNASE":
            recorder.record(ref, int(start), dnase_norm, "dnase_norm")
        return dnase_norm, dnase_slope

    def patched_get_signal_atac(self, ref, start, end, *args, **kwargs):
        f, sf, r, sr = orig_get_signal_atac(self, ref, start, end, *args, **kwargs)
        if assay_u == "ATAC" and not paired_end:
            combined = [float(a) + float(b) for a, b in zip(f, r)]
            recorder.record(ref, int(start), combined, "atac_norm_f_plus_atac_norm_r")
        return f, sf, r, sr

    def patched_predict(self, X, *args, **kwargs):
        if assay_u == "ATAC" and paired_end and ctx.get("chrom") is not None:
            import numpy as np

            arr = np.asarray(X)
            if arr.ndim == 2 and arr.shape[1] >= 8:
                s = (
                    np.nan_to_num(arr[:, 0])
                    + np.nan_to_num(arr[:, 2])
                    + np.nan_to_num(arr[:, 4])
                    + np.nan_to_num(arr[:, 6])
                )
                recorder.record(
                    str(ctx["chrom"]),
                    int(ctx["start"]),
                    s,
                    "atac_paired_hmm_input_norm_sum",
                )
        return orig_predict(self, X, *args, **kwargs)

    def patched_grs_iter(self):
        for region in orig_grs_iter(self):
            ctx["chrom"] = region.chrom
            ctx["start"] = region.initial
            yield region

    def patched_atac_seq(args):
        if args.paired_end:
            GenomicRegionSet.__iter__ = patched_grs_iter
        try:
            return orig_atac_seq(args)
        finally:
            if args.paired_end:
                GenomicRegionSet.__iter__ = orig_grs_iter

    sp.GenomicSignal.get_signal = patched_get_signal
    sp.GenomicSignal.get_signal_atac = patched_get_signal_atac
    FP.atac_seq = patched_atac_seq
    GaussianHMM.predict = patched_predict

    _PATCH_STATE.update(
        {
            "recorder": recorder,
            "orig_get_signal": orig_get_signal,
            "orig_get_signal_atac": orig_get_signal_atac,
            "orig_atac_seq": orig_atac_seq,
            "orig_grs_iter": orig_grs_iter,
            "orig_predict": orig_predict,
        }
    )
    return recorder


def uninstall_calling_signal_tee() -> CallingSignalRecorder | None:
    if not _PATCH_STATE:
        return None
    from hmmlearn.hmm import GaussianHMM
    from rgt.GenomicRegionSet import GenomicRegionSet
    from rgt.HINT import Footprinting as FP
    from rgt.HINT import signalProcessing as sp

    sp.GenomicSignal.get_signal = _PATCH_STATE["orig_get_signal"]
    sp.GenomicSignal.get_signal_atac = _PATCH_STATE["orig_get_signal_atac"]
    FP.atac_seq = _PATCH_STATE["orig_atac_seq"]
    GenomicRegionSet.__iter__ = _PATCH_STATE["orig_grs_iter"]
    GaussianHMM.predict = _PATCH_STATE["orig_predict"]
    recorder = _PATCH_STATE["recorder"]
    recorder.close()
    _PATCH_STATE.clear()
    return recorder


def write_tee_meta(
    wig_path: Path,
    *,
    scalar: str,
    assay: str,
    bias_correction: bool,
    paired_end: bool,
    organism: str,
) -> Path:
    meta = wig_path.with_name(wig_path.name + ".meta.json")
    meta.write_text(
        json.dumps(
            {
                "scalar": scalar,
                "assay": assay.upper(),
                "bias_correction": bias_correction,
                "paired_end": paired_end,
                "organism": organism,
                "extraction": "tee_during_footprinting",
                "same_run_as_calling": True,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return meta
