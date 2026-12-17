#!/usr/bin/env python3
"""Run the scATAC and BMMC mini demos.

recommend_caller chooses the caller. This script does not substitute another
one. Pseudobulk and the caller phase run through Autopilot. Ery, Mono, and HSC
are separate units. GWAS tools are not called.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(REPO / "agent"))

from singlecell_spec import (  # noqa: E402
    CHROM,
    CHROM_LENGTH,
    DATASETS,
    GWAS_SKIPPED,
    PEAKSEQ_MERLEN,
    PRE_SHIFTED,
    STRATEGY_CALLER,
    TFS,
    extract_three_motif_meme,
    meme_to_transfac,
    tf_names,
)
from planned_setup import execute_planned_setup  # noqa: E402
from demo_mcp_trace import (  # noqa: E402
    record_step,
    traced_call,
    wait_for_job,
    write_trace,
)
from demo_peer_env import peer_id, peer_root, write_peer_mcp_config  # noqa: E402
from demo_workdir import confirm_execution_workdir  # noqa: E402
from demo_autopilot import (  # noqa: E402
    print_execution,
    run_recorded_manifest,
    singlecell_manifest,
    write_presenter_handoff,
)
from yeti_mcp import McpClient  # noqa: E402


def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(message)


def require_ok(name: str, result: dict) -> dict:
    if not isinstance(result, dict) or result.get("ok") is False:
        detail = json.dumps(result, default=str)[:4000]
        fail(f"{name} failed: {detail}")
    return result


def _published_fimo(path: Path) -> bool:
    return (path / "CTCF" / "MA0139.2" / "fimo.tsv").is_file()


def source_fimo_root() -> Path:
    """chr19 FIMO for the three demo TFs. Prefer the package setup downloaded."""
    candidates: list[Path] = []
    raw = os.environ.get("YETI_DEMO_FIMO_ROOT", "").strip()
    if raw:
        candidates.append(Path(raw))
    candidates.append(ROOT / "resources" / "fimo_chr19")
    text = (ROOT / "resources" / "singlecell_provenance.yaml").read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("fimo_root:"):
            candidates.append(Path(line.split(":", 1)[1].strip().strip("\"'")))
            break
    for path in candidates:
        if _published_fimo(path):
            return path
    fail(
        "motif-agnostic TF annotation needs the chr19 FIMO package from "
        "Zenodo record 24527093 (resources/fimo_chr19). "
        "This demo does not rebuild that scan."
    )


def chr19_fimo(dest: Path) -> Path:
    """Keep chr19 rows of the three demo motifs. The shared cache is not modified."""
    source = source_fimo_root()
    dest.mkdir(parents=True, exist_ok=True)
    for row in TFS:
        src = source / row["name"] / row["accession"] / "fimo.tsv"
        if not src.is_file():
            fail(f"existing FIMO scan has no {row['name']} {row['accession']}: {src}")
        out = dest / row["name"] / row["accession"] / "fimo.tsv"
        out.parent.mkdir(parents=True, exist_ok=True)
        kept = 0
        with src.open(encoding="utf-8", errors="replace") as inp, out.open("w", encoding="utf-8") as fh:
            header = inp.readline()
            fh.write(header)
            for line in inp:
                fields = line.split("\t")
                if len(fields) > 2 and fields[2] == CHROM:
                    fh.write(line)
                    kept += 1
        if kept == 0:
            fail(f"{row['name']} has no {CHROM} rows in {src}")
    return dest


def load_dataset(kind: str) -> tuple[Path, dict]:
    directory = ROOT / DATASETS[kind]["directory"]
    manifest_path = directory / "manifest.json"
    if not manifest_path.is_file():
        fail(
            f"missing {manifest_path}. "
            "setup_demo.sh and this runner download it from Zenodo record 24527093."
        )
    manifest = json.loads(manifest_path.read_text())
    region = manifest.get("region") or {}
    if (region.get("chrom"), region.get("end_0based")) != (CHROM, CHROM_LENGTH):
        fail(f"{kind} manifest is not the chr19 Mini Reference window")
    if manifest.get("pre_shifted") != PRE_SHIFTED:
        fail(f"{kind} manifest pre_shifted is not {PRE_SHIFTED}")
    fragments = directory / str(manifest["fragments"])
    if not fragments.is_file():
        fail(f"missing fragments: {fragments}")
    return directory, manifest


def write_tf_assets(dest: Path) -> dict[str, Path]:
    from setup_resources import host_demo_state

    meme_src = host_demo_state() / "reference" / "motifs" / "jaspar2026_mini.meme"
    if not meme_src.is_file():
        fail("Mini Reference motifs are not unpacked. Run ./setup_demo.sh first.")
    dest.mkdir(parents=True, exist_ok=True)
    meme_text = extract_three_motif_meme(meme_src.read_text())
    meme = dest / "jaspar2026_tf3.meme"
    meme.write_text(meme_text, encoding="utf-8")
    transfac = dest / "jaspar2026_tf3.transfac"
    transfac.write_text(meme_to_transfac(meme_text), encoding="utf-8")
    tf_list = dest / "tf_list.txt"
    tf_list.write_text("".join(f"{name}\n" for name in tf_names()), encoding="utf-8")
    fimo = chr19_fimo(dest / "fimo_chr19")
    labels = dest / "motif_labels"
    if labels.exists():
        shutil.rmtree(labels)
    for row in TFS:
        (labels / row["name"] / row["accession"]).mkdir(parents=True)
    return {"meme": meme, "transfac": transfac, "tf_list": tf_list, "labels": labels, "fimo": fimo}


async def run_example(
    client: McpClient,
    kind: str,
    strategy: str,
    assets: dict[str, Path],
    reports: list[dict],
    trace: list[dict],
    peer: str,
    run_root: Path,
    limitations: list[str] | None = None,
) -> None:
    from setup_resources import host_demo_state

    base = f"{kind}/{strategy}"
    reference_root = host_demo_state() / "reference"
    directory, manifest = load_dataset(kind)
    spec = DATASETS[kind]
    request = (ROOT / spec["request"]).read_text().strip()
    print(request)
    fragments = directory / str(manifest["fragments"])
    barcodes = None
    barcode_map = None
    if spec["mode"] == "library":
        barcodes = directory / str(manifest["barcodes"])
        if not barcodes.is_file():
            fail(f"missing barcodes: {barcodes}")
    else:
        barcode_map = directory / str(manifest["barcode_map"])
        if not barcode_map.is_file():
            fail(f"missing barcode map: {barcode_map}")
    recommend_args = {
        "assay": spec["assay"],
        "goal": "balanced",
        "compute": "cpu",
        "gpu_available": False,
        "strategy": strategy,
    }
    if spec["cell_line"]:
        recommend_args["cell_line"] = spec["cell_line"]
    if manifest.get("n_barcodes"):
        recommend_args["n_barcodes"] = int(manifest["n_barcodes"])
    recommended = require_ok(
        "recommend_caller",
        await traced_call(
            client, "recommend_caller", recommend_args, trace,
            step=f"{base}/recommend_caller", timeout=300,
        ),
    )
    caller = recommended.get("suggested_caller")
    if not caller:
        fail("recommend_caller returned no suggested_caller")
    recorded = STRATEGY_CALLER[strategy]
    if caller != recorded:
        print(
            f"profiled recommendation is {caller}; the unprofiled snapshot was {recorded}. "
            f"Using {caller}."
        )
    print(recommended.get("explanation") or "")
    plan = require_ok(
        "plan_request",
        await traced_call(
            client,
            "plan_request",
            {
                "input_mode": "call_with_registry",
                "data_source": "user_paths",
                "assay": spec["assay"],
                "genome": "hg38",
                "goal": "footprint_motif",
                "caller": caller,
                "fragments": str(fragments),
                "confirm": True,
            },
            trace,
            step=f"{base}/plan_request",
        ),
    )
    manifest_body = singlecell_manifest(
        kind=kind,
        strategy=strategy,
        caller=str(caller),
        recommendation=recommended,
        request_plan=plan,
        fragments=str(fragments),
        barcodes=str(barcodes) if barcodes else None,
        barcode_map=str(barcode_map) if barcode_map else None,
        cell_line=str(spec.get("cell_line") or ""),
        tf_list=str(assets["tf_list"]) if strategy == "motif-informed" else None,
        limitations=list(limitations or []),
        session_name=f"{peer}_{kind}_{strategy.replace('-', '_')}",
        runs_root=run_root,
    )
    await execute_planned_setup(
        client,
        plan,
        {
            "caller": caller,
            "bam": "",
            "peaks": "",
            "fragments": str(fragments),
            "assay": spec["assay"],
            "genome": "hg38",
            "readlen": PEAKSEQ_MERLEN,
            "mapdir": str(reference_root / "mapdir"),
            "assemseqdir": str(reference_root / "assemseq"),
            "rgtdata": str(run_root / "rgtdata"),
        },
        traced_call=traced_call,
        require_ok=require_ok,
        wait_for_job=wait_for_job,
        fail=fail,
        trace=trace,
        step_prefix=base,
    )
    result = run_recorded_manifest(manifest_body)
    handoff = print_execution(result)
    print(handoff)
    reports.append({
        "dataset": kind,
        "strategy": strategy,
        "caller": caller,
        "handoff": handoff,
        "ok": result.get("ok") is True,
    })
    if not result.get("ok"):
        fail(f"autopilot failed for {kind} {strategy}")


def output_file_tag(kinds: list[str], strategies: list[str]) -> str:
    """Stable artifact basename so peers can run in parallel without clobbering outputs."""
    if len(kinds) == 1 and len(strategies) == 1:
        return f"{kinds[0]}_{strategies[0].replace('-', '_')}"
    if len(kinds) == 1:
        return kinds[0]
    return "_".join(kinds)


def selected(dataset: str, strategy: str) -> tuple[list[str], list[str]]:
    if dataset == "all":
        kinds = ["scatac", "bmmc"]
    elif dataset in DATASETS:
        kinds = [dataset]
    else:
        fail("dataset must be scatac, bmmc, or all")
    if strategy == "both":
        strategies = ["motif-agnostic", "motif-informed"]
    elif strategy in STRATEGY_CALLER:
        strategies = [strategy]
    else:
        fail("strategy must be motif-agnostic, motif-informed, or both")
    return kinds, strategies


def render_index(reports: list[dict]) -> str:
    lines = [
        "# Demo execution index",
        "",
        "Each execution has its own report. This index lists Autopilot paths and does not repeat the analysis.",
        "",
    ]
    if not reports:
        lines.append("No example returned a report.")
        lines.append("")
    for row in reports:
        lines.append(f"## {row.get('dataset')} {row.get('strategy')}")
        lines.append("")
        if row.get("paused"):
            lines.append(str(row["paused"]))
            lines.append("")
            continue
        lines.append((row.get("handoff") or "Autopilot report: not returned").rstrip())
        lines.append("")
    return "\n".join(lines) + "\n"


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--strategy", default="both")
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="When running multiple examples in one process, finish the rest if one fails.",
    )
    parser.add_argument(
        "--accept-workdir",
        action="store_true",
        help="Skip interactive workdir prompt (also YETI_DEMO_ACCEPT_WORKDIR=1).",
    )
    args = parser.parse_args()
    kinds, strategies = selected(args.dataset, args.strategy)
    file_tag = output_file_tag(kinds, strategies)
    peer = peer_id(file_tag)
    run_root = peer_root(peer)
    example_errors: list[str] = []
    from setup_resources import host_demo_state, install_singlecell_resources, load_manifest

    state = host_demo_state()
    setup = state / "logs" / "setup_summary.json"
    if not setup.is_file() or json.loads(setup.read_text()).get("ok") is not True:
        fail("setup_demo.sh has not completed")
    reference = json.loads((state / "reference" / "manifest.json").read_text())
    if reference.get("assembly") != "GRCh38" or reference.get("chromosomes") != [CHROM]:
        fail("unpacked reference is not the chr19 Mini Reference")

    trace: list[dict] = []
    cache = state / "download-cache"
    cache.mkdir(parents=True, exist_ok=True)
    install_started = time.perf_counter()
    install_summary: dict = {"stages": {}}
    install_singlecell_resources(
        load_manifest(require_resources=True),
        cache,
        install_summary,
        names=set(kinds) | {"fimo_chr19"},
    )
    for name, stage in (install_summary.get("stages") or {}).items():
        stage_row = dict(stage)
        pkg_seconds = float(stage_row.pop("seconds", 0) or 0)
        record_step(
            trace,
            step=f"data/install_{name}",
            tool="install_demo_package",
            ok=True,
            seconds=pkg_seconds,
            **stage_row,
        )
    record_step(
        trace,
        step="data/install_singlecell",
        tool="install_singlecell_resources",
        ok=True,
        seconds=time.perf_counter() - install_started,
    )
    assets_started = time.perf_counter()
    assets = write_tf_assets(run_root / "assets")
    record_step(
        trace,
        step="assets/write_tf_assets",
        tool="local",
        ok=True,
        seconds=time.perf_counter() - assets_started,
    )
    reports: list[dict] = []
    os.chdir(REPO)
    config = write_peer_mcp_config(run_root)
    print(f"peer {peer} runs_root {run_root}")
    try:
        async with McpClient(config_path=config, root=REPO, servers=["yeti-footprint"]) as client:
            names = {item["name"] for item in client.summarize_tools()}
            for required in ("recommend_caller", "plan_request", "plan_workdir"):
                if required not in names:
                    fail(f"MCP server did not register {required}")
            await confirm_execution_workdir(
                client,
                trace,
                step_prefix="singlecell",
                accept_workdir=args.accept_workdir,
            )
            for kind in kinds:
                for strategy in strategies:
                    print(f"example {kind} {strategy}")
                    try:
                        await run_example(
                            client, kind, strategy, assets, reports, trace,
                            peer, run_root,
                            limitations=list(reference.get("known_limitations") or []) + [GWAS_SKIPPED],
                        )
                    except SystemExit as exc:
                        detail = exc.code if isinstance(exc.code, str) else f"{kind}/{strategy} failed"
                        if not any(
                            row.get("dataset") == kind and row.get("strategy") == strategy
                            for row in reports
                        ):
                            reports.append({
                                "dataset": kind,
                                "strategy": strategy,
                                "paused": detail,
                            })
                        if not args.continue_on_error:
                            raise
                        label = f"{kind}/{strategy}"
                        example_errors.append(label)
                        record_step(
                            trace,
                            step=f"example/{label}",
                            tool="run_example",
                            ok=False,
                            seconds=0.0,
                            error=detail,
                        )
                        print(f"ERROR: example {label} failed; continuing", file=sys.stderr)
    finally:
        index = render_index(reports)
        write_presenter_handoff(run_root / "presenter_handoff.txt", index)
        trace_extra = {
            "demo": "singlecell",
            "datasets": kinds,
            "strategies": strategies,
            "file_tag": file_tag,
            "peer": peer,
            "runs_root": str(run_root),
            "example_errors": example_errors,
        }
        trace_dir = state / "logs"
        trace_dir.mkdir(parents=True, exist_ok=True)
        write_trace(trace_dir / f"run_singlecell_{file_tag}_tool_trace.json", trace, extra=trace_extra)
        write_trace(run_root / "tool_trace.json", trace, extra=trace_extra)
    print(index)
    if example_errors:
        print(
            "ERROR: one or more examples failed: " + ", ".join(example_errors),
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
