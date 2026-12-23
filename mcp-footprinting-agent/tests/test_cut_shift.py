"""Tn5 +4/-5 is one rule for every caller, including empty-record handling."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

ASSAY_SH = Path(__file__).resolve().parents[1] / "drivers" / "_lib" / "assay.sh"


def _assay(fn: str, *args: str) -> subprocess.CompletedProcess[str]:
    quoted = " ".join(shlex.quote(arg) for arg in args)
    script = f'source "{ASSAY_SH}"; {fn} {quoted}'
    return subprocess.run(
        ["bash", "-c", script],
        check=False,
        capture_output=True,
        text=True,
    )


def test_tn5_empty_record_stops_for_atac_scatac_and_deaminase():
    for assay in ("ATAC-seq", "scATAC", "deaminase"):
        result = _assay("assay_resolve", assay, "")
        assert result.returncode != 0, assay
        assert "4/-5 was not assumed" in result.stderr


def test_dnase_empty_record_does_not_need_a_tn5_shift():
    result = _assay("assay_resolve", "DNase-seq", "")
    assert result.returncode == 0
    assert result.stdout.strip() == "DNASE"


def test_confirmed_tn5_records_resolve_the_same_way_for_every_assay():
    assert _assay("assay_resolve", "ATAC-seq", "0").stdout.strip() == "ATAC"
    assert _assay("assay_resolve", "scATAC", "4/-5").stdout.strip() == "PRESHIFT45"
    assert _assay("assay_resolve", "deaminase", "4/-4").stdout.strip() == "PRESHIFT44"


def test_bam_to_bw_shift_follows_assay_and_the_confirmed_record():
    assert _assay("assay_bam_to_bw_shift", "ATAC-seq", "0").stdout.strip() == "4 5"
    assert _assay("assay_bam_to_bw_shift", "deaminase", "0").stdout.strip() == "4 5"
    assert _assay("assay_bam_to_bw_shift", "ATAC-seq", "4/-5").stdout.strip() == "0 0"
    assert _assay("assay_bam_to_bw_shift", "scATAC", "4/-4").stdout.strip() == "0 1"
    assert _assay("assay_bam_to_bw_shift", "DNase-seq", "0").stdout.strip() == "0 1"
    empty = _assay("assay_bam_to_bw_shift", "ATAC-seq", "")
    assert empty.returncode != 0
