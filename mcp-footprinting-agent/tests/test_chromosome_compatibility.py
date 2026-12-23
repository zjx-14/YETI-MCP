"""Unknown chromosome names and length conflicts ask the user and do not run."""

from pathlib import Path

from mcp_footprint.chromosome_gate import check_local_inputs, execution_block


def test_bed_coordinate_and_unknown_contig_asks(tmp_path: Path):
    peaks = tmp_path / "peaks.bed"
    peaks.write_text("chrUnknown\t10\t40\n", encoding="utf-8")
    sizes = tmp_path / "chrom.sizes"
    sizes.write_text("chr1\t1000\n", encoding="utf-8")
    report = check_local_inputs(
        genome="hg38",
        genome_confirmation="confirmed",
        peaks=str(peaks),
        chrom_sizes=str(sizes),
        require_reference=True,
    )
    assert report is not None
    assert report.get("status") == "BLOCKED"
    blocked = execution_block(report)
    assert blocked is not None
    assert blocked["ok"] is False
    assert blocked["needs_confirmation"] is True
    assert blocked["executed"] is False
    assert "confirm" in blocked["ask"].lower()
    assert "change" in blocked["ask"].lower()
