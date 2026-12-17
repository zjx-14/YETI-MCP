"""Synthetic execution records for notebook report tests and the docs example.

These records are fixtures. They do not describe a live caller run.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753de"
    "0000000c4944415408d763f8cf00000003000100d5cdfa5f0000000049454e44ae426082"
)


def write_png(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(PNG)
    return path


def fixture_record(scenario: str, *, figure: Path | None = None, missing: Path | None = None) -> dict[str, Any]:
    """Return one display fixture. ``figure`` is a real image for the complete scenario."""
    if scenario == "complete":
        return _complete(figure)
    if scenario == "failed":
        return _failed()
    if scenario == "partial":
        return _partial()
    if scenario == "multi":
        return _multi(figure)
    if scenario == "missing_figure":
        return _missing(missing)
    raise KeyError(scenario)


def _frozen(**extra: Any) -> dict[str, Any]:
    base = {
        "caller": "TOBIAS",
        "assay": "ATAC-seq",
        "genome": "hg38",
        "pre_shifted": "0",
        "scope_mode": "max_motifs",
        "cell_line": "GM12878",
        "chroms": ["chr19"],
        "peaks_source": "supply",
        "input_kind": "bam",
        "paths": {
            "bam": "/data/fixture/reads.bam",
            "peaks": "/data/fixture/peaks.narrowPeak",
        },
    }
    base.update(extra)
    return base


def _complete(figure: Path | None) -> dict[str, Any]:
    return {
        "schema_version": 2,
        "execution_id": "example_complete:2026-01-01T00:00:00Z",
        "mode": "autopilot",
        "status": "complete",
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:00:12Z",
        "elapsed_s": 12.5,
        "elapsed_source": "monotonic",
        "purpose": "Demonstrate notebook report rendering from an execution record.",
        "unit_failure_policy": "skip_remaining",
        "frozen_config": _frozen(),
        "recommendation": {
            "suggested_caller": "TOBIAS",
            "objective": "motif-informed footprint on chr19",
            "preference": {"accuracy": 0.5, "speed": 0.2},
            "explanation": "The stored recommendation names TOBIAS for this motif-informed objective.",
            "resource_estimate": {"wall": "1.5 h", "memory": "8 GiB"},
        },
        "estimated_resources": {
            "status": "recorded",
            "wall": "1.5 h",
            "memory": "8 GiB",
            "source": "recommendation.resource_estimate",
        },
        "measured_resources": {"status": "not_recorded", "wall_hours": None, "peak_mem_gb": None, "source": None},
        "execution": {"mode": "local", "executor_id": "", "scheduler": "none"},
        "presentation": {
            "skipped_analyses": ["Downstream motif stage was not in the recorded phase list."],
        },
        "figure_delivery": {
            "analysis_ok": True,
            "figures": [
                {
                    "category": "footprint_count",
                    "execution": "generated",
                    "decision": "ready",
                    "figure": str(figure) if figure else "",
                    "reason": "counts from the recorded delivery",
                },
                {
                    "category": "length_ridge",
                    "execution": "pending",
                    "decision": "ready",
                    "reason": "drawing was not recorded",
                },
            ],
        },
        "result_paths": [
            {"kind": "summary", "path": "/data/fixture/results_summary/SUMMARY.md"},
        ],
        "errors": [],
        "units": [_unit("demo", "complete", 12.5, phases=[_phase("caller", "complete", 10.0, measured=True)])],
    }


def _failed() -> dict[str, Any]:
    record = _complete(None)
    record["execution_id"] = "example_failed:2026-01-01T00:00:00Z"
    record["status"] = "failed"
    record["finished_at"] = "2026-01-01T00:00:04Z"
    record["elapsed_s"] = 4.0
    record["purpose"] = "Fixture for a failed caller phase."
    record["figure_delivery"] = {"analysis_ok": False, "figures": []}
    record["errors"] = [{"kind": "workflow", "message": "phase caller failed"}]
    record["units"] = [_unit(
        "demo",
        "failed",
        4.0,
        phases=[_phase("caller", "failed", 4.0, error="phase caller failed")],
    )]
    return record


def _partial() -> dict[str, Any]:
    record = _complete(None)
    record["execution_id"] = "example_partial:2026-01-01T00:00:00Z"
    record["status"] = "failed"
    record["purpose"] = "Fixture for one completed unit and one skipped unit."
    record["figure_delivery"] = {"unit_scoped": True, "figures": [], "units": []}
    record["units"] = [
        _unit("alpha", "complete", 6.0, phases=[_phase("caller", "complete", 6.0)]),
        _unit("beta", "skipped", None, phases=[_phase("caller", "skipped", None)]),
    ]
    record["units"][1]["elapsed_s"] = None
    return record


def _multi(figure: Path | None) -> dict[str, Any]:
    record = _complete(None)
    record["execution_id"] = "example_multi:2026-01-01T00:00:00Z"
    record["status"] = "failed"
    record["purpose"] = "Fixture for three cell-type units with one skipped unit."
    record["frozen_config"] = _frozen(assay="scATAC", scatac_mode="by-celltype")
    record["figure_delivery"] = {"unit_scoped": True, "figures": [], "units": []}
    ery = _unit("Ery", "complete", 5.0, cell_types=["Ery"], phases=[
        _phase("prep_chain", "complete", 2.0),
        _phase("caller", "complete", 3.0),
    ])
    if figure is not None:
        ery["figure_delivery"] = {
            "figures": [{
                "category": "footprint_count",
                "execution": "generated",
                "decision": "ready",
                "figure": str(figure),
            }],
        }
    mono = _unit("Mono", "failed", 1.0, cell_types=["Mono"], phases=[
        _phase("prep_chain", "failed", 1.0, error="phase prep_chain failed"),
    ])
    hsc = _unit("HSC", "skipped", None, cell_types=["HSC"], phases=[
        _phase("prep_chain", "skipped", None),
        _phase("caller", "skipped", None),
    ])
    hsc["elapsed_s"] = None
    record["units"] = [ery, mono, hsc]
    return record


def _missing(missing: Path | None) -> dict[str, Any]:
    record = _complete(None)
    record["execution_id"] = "example_missing_figure:2026-01-01T00:00:00Z"
    record["purpose"] = "Fixture for a generated figure whose file is absent."
    record["figure_delivery"] = {
        "figures": [{
            "category": "footprint_count",
            "execution": "generated",
            "decision": "ready",
            "figure": str(missing or "missing.png"),
        }],
    }
    record["units"][0]["figure_delivery"] = record["figure_delivery"]
    return record


def _unit(unit_id: str, status: str, elapsed: float | None, *, phases: list[dict[str, Any]], cell_types: list[str] | None = None) -> dict[str, Any]:
    config: dict[str, Any] = {"caller": "TOBIAS"}
    if cell_types is not None:
        config["cell_types"] = cell_types
    return {
        "unit_id": unit_id,
        "status": status,
        "started_at": "2026-01-01T00:00:00Z",
        "finished_at": "2026-01-01T00:00:12Z" if status == "complete" else None,
        "elapsed_s": elapsed,
        "elapsed_source": "monotonic" if elapsed is not None else None,
        "phases": phases,
        "run_dir": f"/data/fixture/{unit_id}",
        "job_id": None,
        "out_name": unit_id,
        "inputs": {"bam": "/data/fixture/reads.bam"},
        "config": config,
        "result_paths": [],
        "errors": [],
        "figure_delivery": None,
    }


def _phase(name: str, status: str, elapsed: float | None, *, error: str | None = None, measured: bool = False) -> dict[str, Any]:
    measured_block = {"status": "not_recorded", "wall_hours": None, "peak_mem_gb": None, "source": None}
    if measured:
        measured_block = {
            "status": "recorded",
            "wall_hours": 0.25,
            "peak_mem_gb": 9.5,
            "source": "phase_return",
        }
    return {
        "phase": name,
        "status": status,
        "started_at": "2026-01-01T00:00:00Z" if status not in {"skipped", "not_recorded"} else None,
        "finished_at": "2026-01-01T00:00:10Z" if status == "complete" else None,
        "elapsed_s": elapsed,
        "elapsed_source": "monotonic" if elapsed is not None else None,
        "run_dir": None,
        "job_id": "41" if measured else None,
        "error": error,
        "measured_resources": measured_block,
    }
