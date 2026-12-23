"""Plan lists environment setup and preprocessing as separate major steps."""

from mcp_footprint.estimate_table import build_step_schedule
from mcp_footprint.plan_majors import major_id
from mcp_footprint.request_plan import _drop_present_downloads


def _row(name, tool, hours, **extra):
    body = {
        "id": extra.pop("id", tool),
        "name": name,
        "tool": tool,
        "kind": extra.pop("kind", "setup"),
        "hours": hours,
        "estimated_hours": hours,
        "counted": extra.pop("counted", isinstance(hours, (int, float)) and hours > 0),
        "note": extra.pop("note", ""),
    }
    body.update(extra)
    return body


def test_environment_and_preprocessing_are_different_majors():
    assert major_id({"tool": "pull_container_images", "id": "pull_container_images:dnase2tf"}) == "environment"
    assert major_id({"tool": "build_peakseq_mapdir", "id": "build_peakseq_mapdir"}) == "preprocess"
    assert major_id({"tool": "submit_job", "id": "submit_job"}) == "calling"
    assert major_id({"id": "validate", "name": "validate", "kind": "compute"}) == "calling"
    assert major_id({"id": "motif", "name": "Motif annotation", "kind": "compute"}) == "motif"
    assert major_id({"id": "scatac_pseudobulk", "name": "scatac_pseudobulk", "kind": "compute"}) == "preprocess"


def test_plan_lists_only_steps_that_will_run():
    forecast = {
        "locked_steps": [
            _row("plan_setup_environment", "plan_setup_environment", 0.05),
            _row("plan_workdir", "plan_workdir", 0.05),
            _row("dnase2tf", "pull_container_images", 0.0, id="pull_container_images:dnase2tf", counted=False, skipped=True, note="dnase2tf is already present; do not download"),
            _row("biotools", "pull_container_images", 1.2, id="pull_container_images:biotools"),
            _row("mini_reference", "prepare_demo", 0.0, id="prepare_demo:mini_reference", counted=False, skipped=True, note="mini_reference is already present; do not download"),
            _row("build_peakseq_mapdir", "build_peakseq_mapdir", 0.02),
            _row("ensure_references", "ensure_references", 0.0, counted=False, note="the file is already present and can be reused", reused=True),
            _row("validate", "validate", 0.01, id="validate", kind="compute"),
            _row("Motif annotation", "motif", 0.12, id="motif", kind="compute"),
        ],
    }
    setup = [
        {"tool": "plan_workdir", "reason": "confirm"},
        {"tool": "plan_setup_environment", "reason": "plan"},
        {"tool": "run_setup_environment", "reason": "run"},
        {"tool": "prepare_demo", "reason": "demo"},
        {"tool": "pull_container_images", "reason": "images"},
        {"tool": "ensure_references", "reason": "refs"},
        {"tool": "build_peakseq_mapdir", "reason": "peakseq"},
    ]
    out = _drop_present_downloads(forecast, setup, workdir_confirmed=True)
    tools = [step["tool"] for step in out["resolved_setup_steps"]]
    assert "plan_workdir" not in tools
    assert "prepare_demo" not in tools
    assert "ensure_references" not in tools
    assert "pull_container_images" in tools
    assert "build_peakseq_mapdir" in tools
    assert "run_setup_environment" in tools
    names = [row["name"] for row in out["locked_steps"]]
    assert "dnase2tf" not in names
    assert "mini_reference" not in names
    assert "ensure_references" not in names
    assert "plan_workdir" not in names
    assert "biotools" in names
    assert "build_peakseq_mapdir" in names
    listed = out["downloads_and_prep"]["markdown_table"]
    assert "already present" not in listed
    assert "biotools" in listed
    assert "mini_reference" not in listed
    completed = [row["name"] for row in out["completed_steps"]]
    assert "mini_reference" in completed
    assert "dnase2tf" in completed
    assert "biotools" not in completed
    assert "build_peakseq_mapdir" not in completed
    assert "already complete" in out["completed_markdown_table"]

    schedule = build_step_schedule(out)
    majors = [row["name"] for row in schedule["major_rows"]]
    assert majors[:2] == ["Environment setup", "Preprocessing"]
    assert "Calling" in majors
    assert "Motif annotation" in majors
    detail = schedule["detail_markdown_table"]
    assert "biotools" in detail
    assert "build_peakseq_mapdir" in detail
    assert "dnase2tf" not in detail
    assert "ensure_references" not in detail
    assert "| Environment setup |" in schedule["markdown_table"]
    assert "| Preprocessing |" in schedule["markdown_table"]


def test_a_major_sums_estimated_steps_and_names_the_rest():
    schedule = build_step_schedule({
        "locked_steps": [
            _row("plan_setup_environment", "plan_setup_environment", 0.05),
            _row("tobias", "pull_container_images", None, id="pull_container_images:tobias"),
            _row("biotools", "pull_container_images", 0.17, id="pull_container_images:biotools"),
            _row("scatac_pseudobulk", "run_prep", None, id="scatac_pseudobulk", kind="compute"),
            _row("peaks_optional", "run_peak_calling", None, id="peaks_optional", kind="compute"),
            _row("prepare_run", "prepare_run", 0.1),
        ],
    })
    by_name = {row["name"]: row for row in schedule["major_rows"]}
    environment = by_name["Environment setup"]
    preprocessing = by_name["Preprocessing"]
    assert environment["hours"] == 0.22
    assert environment["unestimated_steps"] == ["tobias"]
    assert environment["estimate_complete"] is False
    assert preprocessing["hours"] == 0.1
    assert preprocessing["unestimated_steps"] == ["scatac_pseudobulk", "peaks_optional"]
    table = schedule["markdown_table"]
    assert "| Environment setup | 13 min; unestimated: tobias |" in table
    assert "| Preprocessing | 6 min; unestimated: scatac_pseudobulk, peaks_optional |" in table
    assert "| Environment setup | no estimate |" not in table
    assert "| Preprocessing | no estimate |" not in table


def test_a_major_with_nothing_to_run_is_omitted():
    schedule = build_step_schedule({
        "locked_steps": [
            _row("Motif annotation", "motif", 0.12, id="motif", kind="compute"),
        ],
    })
    names = [row["name"] for row in schedule["major_rows"]]
    assert names == ["Motif annotation"]
    assert "Environment setup" not in schedule["markdown_table"]
    assert "Preprocessing" not in schedule["markdown_table"]
