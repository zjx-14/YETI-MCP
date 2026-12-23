"""Guideline corrections: deaminase Footprint-tools, shared resource curves, pull fallback."""

from pathlib import Path

from mcp_footprint.catalog import BenchmarkCatalog, load_catalog
from mcp_footprint.config import ConfigLoadError, ExecutionConfig, _validate_execution
from mcp_footprint.executor import Executor
from mcp_footprint.registry import load_registry
from mcp_footprint.runs import resolve_caller_assay_token
from mcp_footprint.inspect_guidance import inspect_issue_guidance
from mcp_footprint.workflow_gate import _unready_artifact_ask


def test_footprint_tools_lists_deaminase():
    registry = load_registry(Path(__file__).resolve().parents[1] / "registry" / "tools.yaml")
    info = registry["Footprint-tools"]
    assert "deaminase" in info["assays"]
    token = resolve_caller_assay_token("deaminase", info)
    assert token
    caveat = " ".join(info.get("caveats") or [])
    assert "incompatible" not in caveat.lower()
    assert "pseudo-cutsite" in caveat


def test_chrombpnet_rejects_deaminase_and_asks_to_reselect():
    registry = load_registry(Path(__file__).resolve().parents[1] / "registry" / "tools.yaml")
    try:
        resolve_caller_assay_token("deaminase", registry["ChromBPNet"])
    except ValueError as exc:
        text = str(exc)
        assert "not listed for this caller" in text
        assert "ask the user to choose another caller or assay" in text
    else:
        raise AssertionError("ChromBPNet accepted deaminase")


def test_access_atac_rejects_scatac():
    registry = load_registry(Path(__file__).resolve().parents[1] / "registry" / "tools.yaml")
    try:
        resolve_caller_assay_token("scATAC", registry["ACCESS-ATAC"])
    except ValueError as exc:
        assert "not listed for this caller" in str(exc)
    else:
        raise AssertionError("ACCESS-ATAC accepted scATAC")


def test_resource_curve_ignores_cell_line():
    catalog = BenchmarkCatalog(
        resources=[
            {
                "caller": "HINT",
                "assay": "ATAC",
                "sample": "K562_ATAC",
                "depth": "100pct",
                "wall_hours": 2.0,
                "peak_mem_gb": 8.0,
            },
            {
                "caller": "HINT",
                "assay": "ATAC",
                "sample": "GM12878_ATAC",
                "depth": "100pct",
                "wall_hours": 4.0,
                "peak_mem_gb": 10.0,
            },
        ]
    )
    k562 = catalog.resource_curve("HINT", "ATAC-seq", "K562")
    gm = catalog.resource_curve("HINT", "ATAC-seq", "GM12878")
    other = catalog.resource_curve("HINT", "ATAC-seq", "HepG2")
    assert k562["scope"] == "all_recorded_samples"
    assert k562["samples"] == gm["samples"] == other["samples"]
    assert k562["wall"]["100pct"]["n"] == 2
    assert other["wall"]["100pct"]["median"] == k562["wall"]["100pct"]["median"]


def test_published_curve_keeps_both_cell_lines():
    path = Path(__file__).resolve().parents[1] / "data" / "benchmark_catalog.json"
    catalog = load_catalog(path)
    curve = catalog.resource_curve("RGT-HINT", "ATAC-seq", "K562")
    samples = " ".join(curve.get("samples") or [])
    if curve.get("samples"):
        assert "K562" in samples or "GM12878" in samples
        assert curve["scope"] == "all_recorded_samples"


def test_blocked_probe_still_tries_download_routes(monkeypatch):
    executor = Executor(ExecutionConfig(docker_registry_mirror="docker.1ms.run"))

    def fake_planned(tool: str):
        assert tool == "pull_container_images"
        return {"blocked": True, "note": "every route failed to start"}

    monkeypatch.setattr("mcp_footprint.step_eta.planned_download", fake_planned)
    attempts = executor._pull_attempts("docker://yetifootprint/tobias:latest")
    assert attempts
    assert any("yetifootprint/tobias" in item for item in attempts)


def test_local_ssh_host_asks_to_update_config():
    try:
        _validate_execution(ExecutionConfig(mode="local", ssh_host="cluster"))
    except ConfigLoadError as exc:
        text = str(exc)
        assert "ssh_host" in text
        assert "update the site configuration" in text
    else:
        raise AssertionError("local mode accepted ssh_host")


def test_empty_slurm_partition_asks_to_update_config():
    try:
        _validate_execution(ExecutionConfig(scheduler="slurm"))
    except ConfigLoadError as exc:
        text = str(exc)
        assert "partition" in text
        assert "update the site configuration" in text
    else:
        raise AssertionError("Slurm accepted an empty partition")


def test_unready_motif_asks_before_downstream():
    ask = _unready_artifact_ask("motif.scored_bed", "motif", "MISSING")
    assert "READY" in ask
    assert "ask whether to run" in ask


def test_unsorted_alignment_informs_then_offers_sort():
    guidance = inspect_issue_guidance([{
        "severity": "error",
        "field": "sort_order",
        "message": "alignment is not coordinate-sorted",
    }])
    assert guidance["needs_confirmation"] is True
    assert "Tell the user" in guidance["ask"]
    assert "sort" in guidance["ask"]
    assert guidance["next_steps"][0]["tool"] == "prepare_run"


def test_zero_peaks_informs_then_offers_recall():
    guidance = inspect_issue_guidance([{
        "severity": "error",
        "field": "peaks",
        "message": "peak file parsed to zero usable intervals",
    }])
    assert guidance["needs_confirmation"] is True
    assert "Tell the user" in guidance["ask"]
    assert "run_peak_calling" in guidance["ask"]
    assert "peaks" in guidance["needs_input"]


def test_contig_mismatch_explains_and_asks():
    guidance = inspect_issue_guidance([{
        "severity": "error",
        "field": "chromosome_compatibility",
        "message": "peak contig chrUn is unknown against the alignment",
    }])
    assert guidance["needs_confirmation"] is True
    assert "Explain the mismatch" in guidance["ask"]
    assert "ask the user" in guidance["ask"]
    assert "bam" in guidance["needs_input"]
