"""scATAC prep uses a published 4-core prior when no history is supplied."""

from mcp_footprint.request_plan import (
    estimate_preparation,
    preparation_resource_prior,
    published_prep_prior,
)


def test_library_pseudobulk_uses_the_published_prior_without_records():
    estimate = estimate_preparation(
        "scatac_pseudobulk",
        1_912_206,
        assay="scATAC",
        mode="library",
    )
    assert estimate["estimated_hours"] == round(84 / 3600, 4)
    assert estimate["time_estimation_source"] == "planning_prior"
    assert estimate["time_estimation_method"] == "published_prep_prior"
    assert estimate["n_history"] == 0


def test_peaks_optional_uses_the_published_prior_without_records():
    estimate = estimate_preparation("peaks_optional", 1_912_206, assay="scATAC")
    assert estimate["estimated_hours"] == round(28 / 3600, 4)
    assert estimate["time_estimation_source"] == "planning_prior"


def test_by_celltype_prior_is_one_unit_and_scales_with_fragments():
    hours, note = published_prep_prior(
        "scatac_pseudobulk",
        2_913_320,
        mode="by-celltype",
    )
    assert hours == round((115 / 3) / 3600, 4)
    assert "by-celltype" in note
    doubled, _ = published_prep_prior(
        "scatac_pseudobulk",
        5_826_640,
        mode="by-celltype",
    )
    assert doubled == round(((115 / 3) * 2) / 3600, 4)


def test_missing_fragments_still_returns_the_reference_wall():
    estimate = estimate_preparation("scatac_pseudobulk", None, mode="library")
    assert estimate["estimated_hours"] == round(84 / 3600, 4)
    assert "fragment count missing" in estimate["note"]


def test_matching_history_still_outranks_the_prior():
    records = [{
        "stage": "scatac_pseudobulk",
        "status": "ok",
        "assay": "scATAC",
        "unit": "fragments",
        "executor_id": "hpc",
        "cell_line": "",
        "wall_hours": 0.05,
        "n_fragments": 1_912_206,
        "time_estimation_source": "historical_observation",
    }]
    estimate = estimate_preparation(
        "scatac_pseudobulk",
        1_912_206,
        assay="scATAC",
        executor_id="hpc",
        records=records,
        mode="library",
    )
    assert estimate["estimated_hours"] == 0.05
    assert estimate["time_estimation_source"] == "historical_observation"


def test_other_prep_stages_use_published_priors_without_records():
    downsample = estimate_preparation("downsample", 1_912_206, assay="ATAC-seq")
    assert downsample["estimated_hours"] == round(352 / 3600, 4)
    assert downsample["time_estimation_source"] == "planning_prior"

    cutsite = estimate_preparation(
        "pseudocutsite",
        105_000_000,
        assay="deaminase",
        cell_line="K562",
    )
    assert cutsite["estimated_hours"] == round(7978 / 3600, 4)
    assert cutsite["time_estimation_source"] == "planning_prior"

    prep = estimate_preparation(
        "deaminase_prep",
        250_000_000,
        assay="deaminase",
        cell_line="GM12878",
    )
    assert prep["estimated_hours"] == round((91989 * 4) / 3600, 4)

    fimo = estimate_preparation("peaks_fimo", None, assay="ATAC-seq")
    assert fimo["estimated_hours"] == round(1230 / 3600, 4)

    bedpe = estimate_preparation("bedpe_pseudobulk", 1_912_206, assay="scATAC")
    assert bedpe["estimated_hours"] == round(84 / 3600, 4)


def test_missing_evaluate_methods_use_the_published_reevaluate_prior():
    from mcp_footprint.step_eta import attach_history, load_step_table

    table = load_step_table()
    for caller, hours in (
        ("BinDNase", 0.033),
        ("FLR", 0.297),
        ("MILLIPEDE", 0.319),
        ("msCentipede", 0.119),
    ):
        out = attach_history({}, caller, "DNase-seq", table)
        assert out["evaluate_hours"] == hours
        assert out["evaluate_time_source"] == "historical_observation"


def test_motif_import_is_a_published_zero_hour_step():
    from mcp_footprint.step_eta import forecast_steps

    forecast = forecast_steps(
        caller="TOBIAS",
        assay="ATAC-seq",
        plan=[("caller", "caller"), ("motif", "motif")],
        n_groups=3,
    )
    motif = next(row for row in forecast["steps"] if row["id"] == "motif")
    assert motif["hours"] == 0.0
    assert motif["time_estimation_source"] == "planning_prior"
    assert motif["estimation_fallback_reason"] is None


def test_ranking_prior_covers_three_cell_types_without_records():
    prior = preparation_resource_prior(
        assay="scATAC",
        n_fragments=2_913_320,
        n_units=3,
        call_peaks=True,
    )
    pseudo = round((115 / 3) / 3600, 4)
    peaks = round((28 * (2_913_320 / 1_912_206)) / 3600, 4)
    assert prior["wall_hours"] == round((pseudo + peaks) * 3, 4)
    assert prior["source"] == "planning_prior"
    assert prior["estimate_complete"] is True
