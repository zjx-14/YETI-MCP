"""R-FITTED-SCALE: a fitted wall keeps chromosome fraction and motif count."""

from mcp_footprint.step_eta import (
    apply_launch,
    chrom_fraction,
    motif_wall_factor,
    reference_motif_count,
)


def _fitted_wall() -> dict:
    return {
        "engine_wall": True,
        "caller_hours": 1.5,
        "motif_hours": 0.1,
        "hours": 1.6,
        "ref_cpus": 4,
        "cpu_sensitive": False,
    }


def test_fitted_wall_includes_chromosome_fraction():
    frac, _note = chrom_fraction("chr19", "hg38")
    assert frac is not None and frac < 0.05
    out, notes = apply_launch(
        _fitted_wall(),
        {"chroms": "chr19", "genome": "hg38", "scheduler": "none", "cpus": 4},
    )
    assert out["caller_hours"] == 1.5 * frac
    assert out["motif_hours"] == 0.1 * frac
    assert out["hours"] == round((1.5 + 0.1) * frac, 4)
    assert any("chromosome range" in note for note in notes)
    assert all("not multiplied" not in note for note in notes)

    whole, _notes = apply_launch(
        _fitted_wall(),
        {"chroms": "all", "genome": "hg38", "scheduler": "none", "cpus": 4},
    )
    assert whole["caller_hours"] == 1.5
    assert whole["motif_hours"] == 0.1


def test_motif_informed_wall_scales_by_motif_count():
    panel = reference_motif_count("GM12878")
    assert panel and panel > 3
    factor, note = motif_wall_factor("CENTIPEDE", 3, "GM12878")
    assert factor == 3 / panel
    assert "3 motifs" in note
    agnostic, _note = motif_wall_factor("HINT", 3, "GM12878")
    assert agnostic == 1.0
