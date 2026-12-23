"""Resource profiles: ACCESS-ATAC deaminase reads, GPU callers in fitted sets."""

from mcp_footprint.resource_engine.normalize import normalize_row
from mcp_footprint.resource_engine.profiles import resolve_profile


def test_access_atac_deaminase_uses_original_reads_profile():
    profile = resolve_profile("deaminase", caller="ACCESS-ATAC")
    assert profile is not None
    assert profile.profile_id == "deaminase_access_atac_reads"
    cut = resolve_profile("deaminase", caller="HINT")
    assert cut is not None
    assert cut.profile_id == "deaminase_pseudocutsite_bam"
    assert resolve_profile("deaminase", caller="ACCESS-ATAC", profile_id="deaminase_pseudocutsite_bam") is None


def test_chrombpnet_and_scprinter_are_fitted_callers():
    assert resolve_profile("ATAC-seq", caller="ChromBPNet") is not None
    assert resolve_profile("DNase-seq", caller="ChromBPNet") is not None
    assert resolve_profile("scATAC", caller="ChromBPNet") is not None
    assert resolve_profile("deaminase", caller="ChromBPNet") is None
    assert resolve_profile("ATAC-seq", caller="scPrinter") is not None
    assert resolve_profile("deaminase", caller="scPrinter") is not None
    assert resolve_profile("deaminase", caller="scPrinter").profile_id == "deaminase_pseudocutsite_bam"


def test_dnase2tf_and_millipede_are_fitted_on_scatac():
    for caller in ("DNase2TF", "MILLIPEDE"):
        profile = resolve_profile("scATAC", caller=caller)
        assert profile is not None
        assert profile.profile_id == "scatac_fragments_cells"
    assert resolve_profile("scATAC", caller="ACCESS-ATAC") is None


def test_dnase2tf_and_millipede_scatac_training_rows_are_eligible():
    for method, sample in (
        ("DNase2TF", "K562_scATAC_1"),
        ("MILLIPEDE", "GM12878_scATAC"),
    ):
        row = normalize_row({
            "method": method,
            "sample": sample,
            "down_sampling_pct": "100",
            "effective_time_h": "1.250",
            "core_max_mem_gib": "6.100",
            "unit_id": f"{sample}/ds_100pct_s0",
        })
        assert not isinstance(row, dict)
        assert row.caller == method
        assert row.profile_id == "scatac_fragments_cells"
        assert row.eligible_for_training


def test_dnase2tf_and_millipede_scatac_models_are_fitted():
    from mcp_footprint.resource_engine.registry_store import (
        load_model_registry,
        packaged_registry_path,
    )

    registry = load_model_registry(packaged_registry_path())
    for caller in ("DNase2TF", "MILLIPEDE"):
        for metric in ("wall_time", "peak_memory"):
            key = f"{caller}|scatac_fragments_cells|{metric}"
            entry = registry["models"][key]
            track = entry["tracks"]["benchmark_only"]
            assert track is not None
            assert track.get("family")
            assert track.get("n_training_records") == 14


def test_access_atac_deaminase_training_row_uses_reads_profile():
    row = normalize_row({
        "method": "ACCESS-ATAC",
        "sample": "K562_deaminase",
        "down_sampling_pct": "100",
        "effective_time_h": "3.063",
        "core_max_mem_gib": "7.384",
        "unit_id": "K562_deaminase/ds_100pct_s0",
    })
    assert not isinstance(row, dict)
    assert row.caller == "ACCESS-ATAC"
    assert row.sample_id == "K562_deaminase"
    assert row.profile_id == "deaminase_access_atac_reads"
    assert row.eligible_for_training
    assert row.primary_scale == 105000000.0


def test_access_atac_deaminase_expanded_sample_name_is_rewritten():
    row = normalize_row({
        "method": "ACCESS-ATAC",
        "sample": "GM12878_deaminase_pseudocutsite_expanded",
        "down_sampling_pct": "50",
        "effective_time_h": "4.120",
        "core_max_mem_gib": "9.554",
        "unit_id": "GM12878_deaminase_pseudocutsite_expanded/ds_50pct_s0",
    })
    assert not isinstance(row, dict)
    assert row.sample_id == "GM12878_deaminase"
    assert row.provenance["unit_id"] == "GM12878_deaminase/ds_50pct_s0"
    hint = normalize_row({
        "method": "RGT-HINT",
        "sample": "K562_deaminase_pseudocutsite_expanded",
        "down_sampling_pct": "100",
        "effective_time_h": "1.254",
        "core_max_mem_gib": "0.424",
        "unit_id": "K562_deaminase_pseudocutsite_expanded/ds_100pct_s0",
    })
    assert not isinstance(hint, dict)
    assert hint.sample_id == "K562_deaminase_pseudocutsite_expanded"
