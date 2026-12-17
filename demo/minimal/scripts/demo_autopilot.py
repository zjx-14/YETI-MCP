"""Demo configuration adapter for the Autopilot executor.

The demo supplies inputs, recommendation, resource limits, and presentation.
``run_autopilot_from_manifest`` runs the phases, records time and figures, and
publishes the report. This module does not call workflow tools itself.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
AGENT = REPO / "mcp-footprinting-agent"
if str(AGENT) not in sys.path:
    sys.path.insert(0, str(AGENT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from singlecell_spec import (  # noqa: E402
    BMMC_CELL_CLASS,
    BMMC_CELL_TYPES,
    CHROM,
    GWAS_SKIPPED,
    PRE_SHIFTED,
)

MOTIF_DOWNSTREAM_GAP = (
    "run_downstream cannot receive extra.fimo_root, motif_db_transfac, or the "
    "three-TF subset. The downstream phase is omitted so motif annotation is "
    "not run against a different database."
)
PEAK_PARAMETER_GAP = (
    "prep_chain does not forward chroms or genome_size to peak calling. "
    "The demo chr19 MACS genome size is not applied."
)
UNWIRED_ANALYSIS_GAP = (
    "Autopilot phases do not call collect_results, analyze_footprints, or "
    "summarize_run. A scientific SUMMARY is recorded only when a phase returns "
    "its run directory."
)
MAX_MOTIFS_GAP = (
    "prepare_run max_motifs is not a manifest field. The recorded demo cap "
    "is not forwarded to the caller phase."
)
RECOMMEND_WITHOUT_BAM_GAP = (
    "recommend_caller cannot profile the pseudobulk BAM. That BAM is created "
    "inside the unit, and Autopilot does not call recommend_caller between phases."
)

BULK_PHASES = ["caller"]
SINGLECELL_PHASES = ["prep_chain", "caller"]
BULK_MAX_WAIT_HOURS = 70 / 60
SINGLECELL_MAX_WAIT_HOURS = 3.0


def activate_peer_env(runs_root: Path) -> None:
    """Point this process at the demo config and the peer runs root."""
    os.environ["FOOTPRINT_MCP_CONFIG"] = str((ROOT / "config" / "demo.yaml").resolve())
    os.environ["FOOTPRINT_MCP_RUNS_ROOT"] = str(Path(runs_root).resolve())
    os.environ["FOOTPRINT_MCP_ALLOW_SHIPPED_CONFIG"] = "0"
    os.environ["FOOTPRINT_MCP_WORKDIR"] = str(REPO)


def bulk_manifest(
    *,
    strategy: str,
    caller: str,
    recommendation: dict[str, Any],
    request_plan: dict[str, Any] | None,
    bam: str,
    peaks: str,
    assay: str,
    cell_line: str,
    chrom: str,
    pre_shifted: Any,
    max_motifs: int,
    limitations: list[str],
    session_name: str,
    runs_root: Path,
) -> dict[str, Any]:
    out_name = f"demo_gm12878_atac_chr19_{strategy.replace('-', '_')}"
    presentation = {
        "demo": "bulk",
        "strategy": strategy,
        "mini_reference_limitations": list(limitations),
        "motif_subset": "CTCF, CEBPB, BCL11A",
        "recorded_max_motifs": int(max_motifs),
        "skipped_analyses": [MOTIF_DOWNSTREAM_GAP, UNWIRED_ANALYSIS_GAP, MAX_MOTIFS_GAP],
    }
    unit: dict[str, Any] = {
        "unit_id": out_name,
        "out_name": out_name,
        "inputs": {"bam": bam, "peaks": peaks},
        "assay": assay,
        "genome": "hg38",
        "caller": caller,
        "cell_line": cell_line,
        "chroms": chrom,
        "peaks_source": "supply",
        "scope_mode": "max_motifs",
        "pre_shifted": pre_shifted,
        "presentation": {"demo": "bulk", "strategy": strategy, "unit_id": out_name},
    }
    user_inputs = _user_inputs(
        assay=assay,
        caller=caller,
        paths={"bam": bam, "peaks": peaks},
        pre_shifted=pre_shifted,
        chroms=chrom,
        cell_line=cell_line,
        scope_mode="max_motifs",
    )
    return _manifest(
        request_plan=request_plan,
        user_inputs=user_inputs,
        units=[unit],
        phases=BULK_PHASES,
        caller=caller,
        out_name=out_name,
        session_name=session_name,
        runs_root=runs_root,
        recommendation=recommendation,
        presentation=presentation,
        max_wait_hours=BULK_MAX_WAIT_HOURS,
    )


def singlecell_manifest(
    *,
    kind: str,
    strategy: str,
    caller: str,
    recommendation: dict[str, Any],
    request_plan: dict[str, Any] | None,
    fragments: str,
    barcodes: str | None,
    barcode_map: str | None,
    cell_line: str,
    tf_list: str | None,
    limitations: list[str],
    session_name: str,
    runs_root: Path,
) -> dict[str, Any]:
    tag = strategy.replace("-", "_")
    motif_informed = strategy == "motif-informed" and bool(tf_list)
    skipped = [
        MOTIF_DOWNSTREAM_GAP,
        PEAK_PARAMETER_GAP,
        UNWIRED_ANALYSIS_GAP,
        RECOMMEND_WITHOUT_BAM_GAP,
        GWAS_SKIPPED,
    ]
    presentation = {
        "demo": "scATAC" if kind == "scatac" else "BMMC",
        "dataset": kind,
        "strategy": strategy,
        "mini_reference_limitations": list(limitations),
        "motif_subset": "CTCF, CEBPB, BCL11A",
        "skipped_analyses": skipped,
    }
    units = _singlecell_units(
        kind=kind,
        tag=tag,
        caller=caller,
        fragments=fragments,
        barcodes=barcodes,
        barcode_map=barcode_map,
        cell_line=cell_line,
        tf_list=tf_list if motif_informed else None,
    )
    paths = {"fragments": fragments}
    mode = "library" if kind == "scatac" else "by-celltype"
    if kind == "scatac" and barcodes:
        paths["barcodes"] = barcodes
    if kind == "bmmc" and barcode_map:
        paths["barcode_map"] = barcode_map
    user_inputs = _user_inputs(
        assay="scATAC",
        caller=caller,
        paths=paths,
        pre_shifted=PRE_SHIFTED,
        chroms=CHROM,
        cell_line=cell_line,
        scope_mode="custom_tf_list" if motif_informed else None,
        tf_list=tf_list if motif_informed else None,
        scatac_mode=mode,
        bam_layout="paired",
    )
    return _manifest(
        request_plan=request_plan,
        user_inputs=user_inputs,
        units=units,
        phases=list(SINGLECELL_PHASES),
        caller=caller,
        out_name=f"demo_{kind}_{tag}",
        session_name=session_name,
        runs_root=runs_root,
        recommendation=recommendation,
        presentation=presentation,
        max_wait_hours=SINGLECELL_MAX_WAIT_HOURS,
    )


def run_recorded_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Write the manifest and run the shared Autopilot executor."""
    from mcp_footprint.workflow_autopilot import run_autopilot_from_manifest

    path = Path(str(manifest["manifest_path"]))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return run_autopilot_from_manifest(str(path))


def print_execution(result: dict[str, Any]) -> str:
    """Show report paths and unit status returned by Autopilot."""
    record = result.get("execution_record") if isinstance(result.get("execution_record"), dict) else {}
    paths = record.get("report_paths") if isinstance(record.get("report_paths"), dict) else {}
    lines = ["Autopilot report:"]
    markdown = paths.get("markdown")
    html = paths.get("html")
    if markdown:
        lines.append(f"  markdown: {markdown}")
    else:
        lines.append("  markdown: not returned")
    if html:
        lines.append(f"  html: {html}")
    else:
        lines.append("  html: not returned")
    if result.get("run_report_error"):
        lines.append(f"  report error: {result.get('run_report_error')}")
    lines.append(f"Run status: {_shown(record.get('status'))}")
    lines.append(f"Run elapsed_s: {_elapsed(record.get('elapsed_s'))}")
    for unit in record.get("units") or []:
        if not isinstance(unit, dict):
            continue
        lines.append(f"Unit {unit.get('unit_id')}:")
        lines.append(f"  status: {_shown(unit.get('status'))}")
        lines.append(f"  elapsed_s: {_elapsed(unit.get('elapsed_s'))}")
        lines.append(f"  out_name: {_shown(unit.get('out_name'))}")
        lines.append(f"  run_dir: {_shown(unit.get('run_dir'))}")
        summaries = [
            str(row.get("path"))
            for row in (unit.get("result_paths") or [])
            if isinstance(row, dict) and row.get("kind") == "summary" and row.get("path")
        ]
        if summaries:
            for summary in summaries:
                lines.append(f"  summary: {summary}")
        else:
            lines.append("  summary: not recorded")
        delivery = unit.get("figure_delivery") if isinstance(unit.get("figure_delivery"), dict) else None
        if delivery is not None:
            owner = delivery.get("unit_id") or unit.get("unit_id")
            lines.append(f"  figure_delivery unit: {owner}")
        for item in unit.get("errors") or []:
            message = item.get("message") if isinstance(item, dict) else item
            if message:
                lines.append(f"  error: {message}")
    return "\n".join(lines) + "\n"


def write_presenter_handoff(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")


def _singlecell_units(
    *,
    kind: str,
    tag: str,
    caller: str,
    fragments: str,
    barcodes: str | None,
    barcode_map: str | None,
    cell_line: str,
    tf_list: str | None,
) -> list[dict[str, Any]]:
    if kind == "scatac":
        return [
            _cell_unit(
                unit_id="pseudobulk",
                out_name=f"demo_scatac_{tag}_pseudobulk",
                inputs={"fragments": fragments, "barcodes": barcodes or ""},
                caller=caller,
                cell_line=cell_line,
                scatac_mode="library",
                tf_list=tf_list,
                presentation={"demo": "scATAC", "unit_id": "pseudobulk", "cell_line": cell_line},
            )
        ]
    units = []
    for cell in BMMC_CELL_TYPES:
        units.append(
            _cell_unit(
                unit_id=cell,
                out_name=f"demo_bmmc_{tag}_{cell}",
                inputs={"fragments": fragments, "barcode_map": barcode_map or ""},
                caller=caller,
                cell_line="",
                scatac_mode="by-celltype",
                cell_types=cell,
                tf_list=tf_list,
                presentation={
                    "demo": "BMMC",
                    "unit_id": cell,
                    "cell_type": cell,
                    "cell_class": BMMC_CELL_CLASS[cell],
                },
            )
        )
    return units


def _cell_unit(
    *,
    unit_id: str,
    out_name: str,
    inputs: dict[str, str],
    caller: str,
    cell_line: str,
    scatac_mode: str,
    tf_list: str | None,
    presentation: dict[str, Any],
    cell_types: str | None = None,
) -> dict[str, Any]:
    unit: dict[str, Any] = {
        "unit_id": unit_id,
        "out_name": out_name,
        "inputs": {key: value for key, value in inputs.items() if value},
        "assay": "scATAC",
        "genome": "hg38",
        "caller": caller,
        "chroms": CHROM,
        "peaks_source": "supply",
        "pre_shifted": PRE_SHIFTED,
        "scatac_mode": scatac_mode,
        "presentation": presentation,
    }
    if cell_types:
        unit["cell_types"] = cell_types
    if cell_line:
        unit["cell_line"] = cell_line
    if tf_list:
        unit["scope_mode"] = "custom_tf_list"
        unit["tf_list"] = tf_list
    return unit


def _user_inputs(
    *,
    assay: str,
    caller: str,
    paths: dict[str, str],
    pre_shifted: Any,
    chroms: str,
    cell_line: str = "",
    scope_mode: str | None = None,
    tf_list: str | None = None,
    scatac_mode: str | None = None,
    bam_layout: str | None = None,
) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "autopilot_config_confirmed": True,
        "workdir_confirmed": True,
        "method_config_confirmed": True,
        "confirm_genome_scope": True,
        "peaks_source": "supply",
        "pre_shifted": pre_shifted,
        "chroms": chroms,
        "assay": assay,
        "genome": "hg38",
        "caller": caller,
        "paths": {key: value for key, value in paths.items() if value},
    }
    if cell_line:
        snap["cell_line"] = cell_line
    if scope_mode:
        snap["scope_mode"] = scope_mode
    if tf_list:
        snap["tf_list"] = tf_list
    if scatac_mode:
        snap["scatac_mode"] = scatac_mode
    if bam_layout:
        snap["bam_layout"] = bam_layout
    return snap


def _manifest(
    *,
    request_plan: dict[str, Any] | None,
    user_inputs: dict[str, Any],
    units: list[dict[str, Any]],
    phases: list[str],
    caller: str,
    out_name: str,
    session_name: str,
    runs_root: Path,
    recommendation: dict[str, Any],
    presentation: dict[str, Any],
    max_wait_hours: float,
) -> dict[str, Any]:
    from mcp_footprint.config import load_config
    from mcp_footprint.figure_plan import bind_delivery, plan_for_request
    from mcp_footprint.workflow_autopilot import build_manifest

    activate_peer_env(runs_root)
    plan = _confirmed_plan(request_plan, user_inputs)
    manifest = build_manifest(
        load_config(),
        request_plan=plan,
        user_inputs=user_inputs,
        session_name=session_name,
        phases=list(phases),
        caller=caller,
        out_name=out_name,
        run_evaluate=False,
        max_wait_hours=max_wait_hours,
        skip_setup=True,
        units=units,
    )
    manifest["recommendation"] = json.loads(json.dumps(recommendation, default=str))
    manifest["presentation"] = json.loads(json.dumps(presentation, default=str))
    manifest["figure_plan"] = plan_for_request(plan, user_inputs, manifest.get("phases") or [])
    manifest["figure_delivery"] = bind_delivery(manifest["figure_plan"])
    return manifest


def _confirmed_plan(request_plan: dict[str, Any] | None, user_inputs: dict[str, Any]) -> dict[str, Any]:
    raw = request_plan if isinstance(request_plan, dict) else {}
    inner = raw.get("plan") if isinstance(raw.get("plan"), dict) else raw
    plan = dict(inner)
    plan["confirmed"] = True
    plan["input_mode"] = plan.get("input_mode") or "call_with_registry"
    plan["data_source"] = plan.get("data_source") or "user_paths"
    plan["assay"] = user_inputs.get("assay")
    plan["genome"] = user_inputs.get("genome") or "hg38"
    plan["caller"] = user_inputs.get("caller")
    plan["goal"] = plan.get("goal") or "footprint_motif"
    plan.pop("units", None)
    return plan


def _shown(value: Any) -> str:
    if value is None or value == "":
        return "not recorded"
    return str(value)


def _elapsed(value: Any) -> str:
    if value is None:
        return "not recorded"
    return str(value)
