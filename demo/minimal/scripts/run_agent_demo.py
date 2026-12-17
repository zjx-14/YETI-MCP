#!/usr/bin/env python3
"""Run the documented bulk demo.

recommend_caller chooses the caller. Confirmed setup steps still run.
The caller phase, its timing, figures, and report are Autopilot's.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(REPO / "agent"))

from demo_mcp_trace import (  # noqa: E402
    record_step,
    traced_call,
    wait_for_job,
    write_trace,
)
from planned_setup import execute_planned_setup  # noqa: E402
from singlecell_spec import PEAKSEQ_MERLEN  # noqa: E402
from demo_peer_env import peer_id, peer_root, write_peer_mcp_config  # noqa: E402
from demo_workdir import confirm_execution_workdir  # noqa: E402
from demo_autopilot import (  # noqa: E402
    bulk_manifest,
    print_execution,
    run_recorded_manifest,
    write_presenter_handoff,
)
from yeti_mcp import McpClient  # noqa: E402


# recommend(assay=ATAC-seq, compute=cpu, gpu_available=False, goal=balanced, strategy=...).
# Each family is scored on its own. These names are the group leaders.
BULK_STRATEGY_CALLER = {
    "motif-agnostic": "DNase2TF",
    "motif-informed": "TOBIAS",
}


def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(message)


def require_ok(name: str, result: dict) -> dict:
    if not isinstance(result, dict) or result.get("ok") is False:
        detail = json.dumps(result, default=str)[:4000]
        fail(f"{name} failed: {detail}")
    return result


def dataset_paths() -> tuple[Path, Path, dict]:
    from setup_resources import host_demo_state

    data = host_demo_state() / "data"
    manifest = json.loads((data / "manifest.json").read_text())
    bams = list(data.glob("*.bam"))
    peaks = list(data.glob("*.narrowPeak"))
    if len(bams) != 1 or len(peaks) != 1:
        fail("example dataset is not unpacked")
    return bams[0], peaks[0], manifest


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--strategy", required=True, choices=tuple(BULK_STRATEGY_CALLER))
    parser.add_argument(
        "--accept-workdir",
        action="store_true",
        help="Skip interactive workdir prompt (also YETI_DEMO_ACCEPT_WORKDIR=1).",
    )
    args = parser.parse_args()
    strategy = args.strategy
    from setup_resources import host_demo_state, install_example_dataset, load_manifest

    state = host_demo_state()
    setup = state / "logs" / "setup_summary.json"
    if not setup.is_file():
        fail("setup_demo.sh has not completed")
    if json.loads(setup.read_text()).get("ok") is not True:
        fail("setup summary is not ok")

    trace: list[dict] = []
    cache = state / "download-cache"
    cache.mkdir(parents=True, exist_ok=True)
    install_started = time.perf_counter()
    install_summary: dict = {"stages": {}}
    install_example_dataset(load_manifest(require_resources=True), cache, install_summary)
    bulk_stage = dict((install_summary.get("stages") or {}).get("bulk", {}))
    bulk_stage.pop("seconds", None)
    record_step(
        trace,
        step="data/install_bulk",
        tool="install_example_dataset",
        ok=True,
        seconds=time.perf_counter() - install_started,
        **bulk_stage,
    )
    manifest = yaml.safe_load((ROOT / "resources" / "manifest.yaml").read_text())
    objective = manifest["objective"]
    bam, peaks, dataset = dataset_paths()
    reference = json.loads((state / "reference" / "manifest.json").read_text())
    if dataset.get("assembly") != "GRCh38" or reference.get("assembly") != "GRCh38":
        fail("dataset and Mini Reference assemblies do not both say GRCh38")
    if dataset.get("assay") != "ATAC-seq":
        fail(f"dataset assay is {dataset.get('assay')}")
    region = dataset["region"]
    ref_region = reference["regions"][0]
    if (region["chrom"], region["start_0based"], region["end_0based"]) != (
        ref_region["chrom"], ref_region["start_0based"], ref_region["end_0based"],
    ):
        fail("dataset window does not match the Mini Reference")
    os.chdir(REPO)
    request = (ROOT / "config" / "request.txt").read_text().strip()
    print(request)
    peer = peer_id(f"bulk_{strategy.replace('-', '_')}")
    run_root = peer_root(peer)
    config = write_peer_mcp_config(run_root)
    print(f"peer {peer} runs_root {run_root}")
    async with McpClient(config_path=config, root=REPO, servers=["yeti-footprint"]) as client:
        init_started = time.perf_counter()
        tools = client.summarize_tools()
        names = {item["name"] for item in tools}
        for required in ("recommend_caller", "plan_request", "plan_workdir", "inspect_inputs"):
            if required not in names:
                fail(f"MCP server did not register {required}")
        record_step(
            trace,
            step="mcp/initialize",
            tool="mcp_client",
            ok=True,
            seconds=time.perf_counter() - init_started,
            tool_count=len(names),
        )
        print(f"MCP server initialized with {len(names)} tools")

        await confirm_execution_workdir(
            client,
            trace,
            step_prefix="bulk",
            accept_workdir=args.accept_workdir,
        )

        inspected = await traced_call(
            client,
            "inspect_inputs",
            {
                "bam": str(bam),
                "peaks": str(peaks),
                "assay": dataset["assay"],
            },
            trace,
            step="bulk/inspect_inputs",
            timeout=300,
        )
        require_ok("inspect_inputs", inspected)

        recommended = await traced_call(
            client,
            "recommend_caller",
            {
                "assay": dataset["assay"],
                "goal": objective["goal"],
                "compute": objective["compute"],
                "gpu_available": False,
                "cell_line": objective["cell_line"],
                "strategy": strategy,
                "bam": str(bam),
                "peaks": str(peaks),
                "n_reads": dataset["read_counts"]["mapped_reads"],
            },
            trace,
            step="bulk/recommend_caller",
            timeout=300,
        )
        require_ok("recommend_caller", recommended)
        caller = recommended.get("suggested_caller")
        if not caller:
            fail("recommend_caller did not return suggested_caller: " + json.dumps(recommended, default=str)[:2000])
        expected = BULK_STRATEGY_CALLER[strategy]
        if caller != expected:
            fail(
                f"live recommendation for {strategy} (goal=balanced) is {caller}; "
                f"the recorded caller is {expected}. No other caller was substituted."
            )
        print("recommendation:")
        print(recommended.get("explanation") or recommended.get("note") or "")

        plan = await traced_call(
            client,
            "plan_request",
            {
                "input_mode": "call_with_registry",
                "data_source": "user_paths",
                "assay": dataset["assay"],
                "genome": "hg38",
                "goal": "footprint_motif",
                "caller": caller,
                "bam": str(bam),
                "peaks": str(peaks),
                "confirm": True,
            },
            trace,
            step="bulk/plan_request",
        )
        require_ok("plan_request", plan)
        modal = (inspected.get("alignment") or {}).get("modal_read_length")
        readlen = int(modal) if modal and int(modal) >= 20 else PEAKSEQ_MERLEN
        await execute_planned_setup(
            client,
            plan,
            {
                "caller": caller,
                "bam": str(bam),
                "peaks": str(peaks),
                "assay": dataset["assay"],
                "genome": "hg38",
                "readlen": readlen,
                "mapdir": str(state / "reference" / "mapdir"),
                "assemseqdir": str(state / "reference" / "assemseq"),
                "rgtdata": str(run_root / "rgtdata"),
            },
            traced_call=traced_call,
            require_ok=require_ok,
            wait_for_job=wait_for_job,
            fail=fail,
            trace=trace,
            step_prefix="bulk",
        )
        manifest_body = bulk_manifest(
            strategy=strategy,
            caller=str(caller),
            recommendation=recommended,
            request_plan=plan,
            bam=str(bam),
            peaks=str(peaks),
            assay=dataset["assay"],
            cell_line=str(objective.get("cell_line") or ""),
            chrom=str(region["chrom"]),
            pre_shifted=objective.get("pre_shifted"),
            max_motifs=int(objective["max_motifs"]),
            limitations=list(reference.get("known_limitations") or []),
            session_name=peer,
            runs_root=run_root,
        )

    result = run_recorded_manifest(manifest_body)
    handoff = print_execution(result)
    write_presenter_handoff(run_root / "presenter_handoff.txt", handoff)
    print(handoff)
    trace_extra = {
        "demo": "bulk",
        "strategy": strategy,
        "goal": "balanced",
        "peer": peer,
        "runs_root": str(run_root),
        "caller": caller,
    }
    trace_dir = state / "logs"
    trace_dir.mkdir(parents=True, exist_ok=True)
    write_trace(trace_dir / "run_tool_trace.json", trace, extra=trace_extra)
    write_trace(trace_dir / f"run_{peer}_tool_trace.json", trace, extra=trace_extra)
    write_trace(run_root / "tool_trace.json", trace, extra=trace_extra)
    if not result.get("ok"):
        fail("autopilot failed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
