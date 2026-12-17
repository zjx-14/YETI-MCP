"""Plan and run benchmark dataset preprocessing from profile + file characteristics.

``fetch_benchmark_data`` only downloads. This module inspects the resolved dataset
(assay, profile, extensions, ``post_process`` tags) and returns an ordered prep
plan equivalent to what the pipeline runs before ``prepare_run``.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .benchmark_data import _lookup_spec, resolve_dataset
from .pipeline_prep_authority import assess_prep_backend
from .prep_parity import attach_prep_authority
from .prep_chain import infer_input_kind, plan_prep_chain

# Stages MCP can submit via ``build_prep_spec`` (not caller / evaluate).
_EXECUTABLE_PREP = frozenset({
    "liftover_fragments",
    "bulk_pe_align",
    "deaminase_prep",
    "pseudocutsite",
    "scatac_pseudobulk",
    "downsample",
    "peaks",
    "peaks_optional",
})

_SKIP_CHAIN = frozenset({
    "prepare_run", "caller", "motif", "motif_import", "evaluate",
})

PLAN_FILENAME = "benchmark_preprocess_plan.json"
STATE_FILENAME = "benchmark_preprocess_state.json"

def _is_fastq(path: str) -> bool:
    p = (path or "").lower()
    return p.endswith((".fastq.gz", ".fq.gz", ".fastq", ".fq"))


def hg38_fragments_path(fragments: str) -> str:
    """Published hg38 fragments path beside the downloaded GEO file."""
    p = Path(fragments)
    name = p.name
    if ".hg38." in name or name.endswith(".hg38.tsv.gz"):
        return str(p)
    if name.endswith(".gz"):
        base = name[:-3]
        return str(p.with_name(f"{base}.hg38.tsv.gz"))
    return str(p.with_name(f"{p.stem}.hg38.tsv.gz"))


def _exists(exists_map: Mapping[str, bool] | None, path: str, *, mode: str = "local") -> bool:
    if not path:
        return False
    if exists_map is not None:
        return bool(exists_map.get(path, False))
    if str(mode or "local").strip().lower() == "ssh":
        raise RuntimeError(
            f"Refusing to stat {path} on the MCP host while execution.mode is ssh."
        )
    return Path(path).exists()


def _step(
    order: int,
    stage: str,
    *,
    status: str,
    inputs: dict[str, str],
    outputs: dict[str, str],
    mcp_tool: str,
    notes: str = "",
    blocked: str = "",
    auto_run: bool = True,
    depends_on: list[int] | None = None,
) -> dict[str, Any]:
    dep = depends_on if depends_on is not None else ([order - 1] if order > 1 else [])
    return {
        "step_id": order,
        "order": order,
        "stage": stage,
        "status": status,
        "auto_run": auto_run,
        "depends_on": dep,
        "mcp_tool": mcp_tool,
        "inputs": inputs,
        "outputs": outputs,
        "notes": notes,
        "blocked_reason": blocked,
        "job_id": None,
    }


def _output_paths(step: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for val in (step.get("outputs") or {}).values():
        if val and "{" not in str(val):
            out.append(str(val))
    return out


def sync_step_statuses_from_disk(
    plan: dict[str, Any],
    exists: Mapping[str, bool] | None,
) -> dict[str, Any]:
    """Refresh ``done`` / keep ``submitted`` without changing the step list."""
    for step in plan.get("steps") or []:
        if step.get("status") in ("blocked", "skipped", "manual"):
            continue
        if step.get("status") == "submitted":
            outs = _output_paths(step)
            if outs and all(_exists(exists, p) for p in outs):
                step["status"] = "done"
            continue
        if step.get("status") == "pending":
            outs = _output_paths(step)
            if outs and all(_exists(exists, p) for p in outs):
                step["status"] = "done"
    return plan


def execution_summary(plan: dict[str, Any], *, prep_run_dir: str | None = None) -> dict[str, Any]:
    steps = plan.get("steps") or []
    prep = [s for s in steps if s.get("auto_run")]
    manual = [s for s in steps if not s.get("auto_run")]
    by_status: dict[str, int] = {}
    for s in steps:
        st = str(s.get("status") or "pending")
        by_status[st] = by_status.get(st, 0) + 1
    nxt = next_auto_step(plan)
    next_step = (
        {
            "step_id": nxt["step_id"],
            "stage": nxt["stage"],
            "depends_on": nxt.get("depends_on") or [],
            "mcp_tool": nxt.get("mcp_tool"),
        }
        if nxt else None
    )
    roadmap = [
        {
            "step_id": s["step_id"],
            "stage": s["stage"],
            "status": s.get("status"),
            "auto_run": s.get("auto_run", True),
            "depends_on": s.get("depends_on") or [],
            "job_id": s.get("job_id"),
        }
        for s in steps
    ]
    base = prep_run_dir or (plan.get("context") or {}).get("prep_run_dir") or ""
    paths: dict[str, str] = {}
    if base:
        paths["plan_path"] = str(Path(base) / PLAN_FILENAME)
        paths["state_path"] = str(Path(base) / STATE_FILENAME)
    return {
        **paths,
        "total_steps": len(steps),
        "auto_steps": len(prep),
        "manual_steps": len(manual),
        "by_status": by_status,
        "next_step": next_step,
        "roadmap": roadmap,
        "prep_complete": next_step is None and not any(
            s.get("status") in ("pending", "submitted", "blocked") for s in prep
        ),
    }


def finalize_plan(
    plan: dict[str, Any],
    *,
    prep_run_dir: str | None = None,
    cfg=None,
    spec: dict[str, Any] | None = None,
    downsample_pct: int = 100,
) -> dict[str, Any]:
    ctx = plan.setdefault("context", {})
    if prep_run_dir:
        ctx["prep_run_dir"] = prep_run_dir
    handoff_order = max((s.get("order") or 0) for s in plan.get("steps") or []) + 1
    steps = plan.get("steps") or []
    if not steps or steps[-1].get("stage") != "prepare_run_handoff":
        bam = ctx.get("bam") or ""
        peaks = ctx.get("peaks") or ""
        steps.append(_step(
            handoff_order,
            "prepare_run_handoff",
            status="manual",
            auto_run=False,
            depends_on=[steps[-1]["step_id"]] if steps else [],
            inputs={"bam": bam, "peaks": peaks, "assay": ctx.get("assay", "")},
            outputs={"run_dir": "caller run via prepare_run → submit_job"},
            mcp_tool="prepare_run",
            notes=(
                "After all auto_run steps are done, call prepare_run(bam=…, peaks=…, "
                "assay=…) then submit_job. Gates (cut-shift, TF scope, method_config) "
                "still apply."
            ),
        ))
    plan["steps"] = steps
    plan["execution"] = execution_summary(plan, prep_run_dir=prep_run_dir)
    pending = [s for s in steps if s.get("status") == "pending" and s.get("auto_run")]
    blocked = [s for s in steps if s.get("status") == "blocked"]
    plan["pending_count"] = len(pending)
    plan["blocked_count"] = len(blocked)
    if cfg is not None:
        attach_prep_authority(plan)
        plan["prep_backend"] = assess_prep_backend(
            plan, cfg, spec=spec, downsample_pct=downsample_pct,
        )
        plan["pipeline_delegate"] = plan["prep_backend"]
    backend = (plan.get("prep_backend") or {}).get("recommended_backend", "mcp_drivers")
    if backend == "legacy_external_runner":
        plan["next"] = (
            "Legacy external runner (see docs/legacy_prep.md). Normal runs: "
            "run_benchmark_preprocess until prep_complete per docs/prep_parity_contract.md."
        )
    else:
        plan["next"] = (
            "Full roadmap is in execution.roadmap. Run run_benchmark_preprocess(submit=True) "
            "repeatedly (one auto step per call) until execution.prep_complete; then "
            "prepare_run_handoff. Prep matches the shipped reference chain — docs/prep_parity_contract.md."
        )
    return plan


def plan_document(plan: dict[str, Any]) -> str:
    return json.dumps(plan, indent=2, sort_keys=False) + "\n"


def load_saved_plan(plan_path: str) -> dict[str, Any] | None:
    p = Path(plan_path)
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def load_saved_state(state_path: str) -> dict[str, Any]:
    p = Path(state_path)
    if not p.is_file():
        return {"steps": {}, "updated_at": None}
    return json.loads(p.read_text(encoding="utf-8"))


def merge_plan_with_state(plan: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    smap = state.get("steps") or {}
    for step in plan.get("steps") or []:
        sid = str(step.get("step_id"))
        rec = smap.get(sid) or smap.get(step.get("step_id"))
        if not rec:
            continue
        if rec.get("status"):
            step["status"] = rec["status"]
        if rec.get("job_id"):
            step["job_id"] = rec["job_id"]
    return plan


def state_document_from_plan(plan: dict[str, Any]) -> dict[str, Any]:
    smap: dict[str, Any] = {}
    for step in plan.get("steps") or []:
        sid = str(step.get("step_id"))
        smap[sid] = {
            "status": step.get("status"),
            "job_id": step.get("job_id"),
            "stage": step.get("stage"),
        }
    return {
        "dataset": plan.get("dataset"),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "steps": smap,
    }


def load_plan_via_executor(ex, plan_path: str, *, max_bytes: int | None = None) -> dict[str, Any] | None:
    if not ex.path_exists(plan_path):
        return None
    res = ex.read_file(plan_path, max_bytes=max_bytes)
    if not res.ok or not (res.stdout or "").strip():
        return None
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return None


def load_state_via_executor(ex, state_path: str, *, max_bytes: int | None = None) -> dict[str, Any]:
    if not ex.path_exists(state_path):
        return {"steps": {}, "updated_at": None}
    res = ex.read_file(state_path, max_bytes=max_bytes)
    if not res.ok or not (res.stdout or "").strip():
        return {"steps": {}, "updated_at": None}
    try:
        return json.loads(res.stdout)
    except json.JSONDecodeError:
        return {"steps": {}, "updated_at": None}


def mark_step_submitted(plan: dict[str, Any], step_id: int, job_id: str | None) -> None:
    for step in plan.get("steps") or []:
        if step.get("step_id") == step_id:
            step["status"] = "submitted"
            step["job_id"] = job_id
            break


def next_auto_step(plan: dict[str, Any]) -> dict[str, Any] | None:
    steps = plan.get("steps") or []
    for idx, step in enumerate(steps):
        if not step.get("auto_run") or step.get("status") != "pending":
            continue
        blocked_by_prior = False
        for prev in steps[:idx]:
            if not prev.get("auto_run"):
                continue
            if prev.get("status") not in ("done", "skipped"):
                blocked_by_prior = True
                break
        if not blocked_by_prior:
            return step
    return None


def plan_benchmark_preprocess(
    cfg,
    dataset: str,
    *,
    caller: str | None = None,
    exists: Mapping[str, bool] | None = None,
    downsample_pct: int = 100,
    downsample_seed: int = 0,
    paired_scatac: bool | None = True,
    auto_peaks: bool = False,
    out_name: str | None = None,
    prep_run_dir: str | None = None,
    downsample_pct_for_backend: int | None = None,
) -> dict[str, Any]:
    """Build an ordered preprocess plan for a catalog dataset after fetch."""
    resolved = resolve_dataset(cfg, dataset, fetch=False, exists=exists)
    spec = _lookup_spec(cfg, dataset) or {}
    pct_backend = (
        int(downsample_pct_for_backend)
        if downsample_pct_for_backend is not None
        else int(downsample_pct)
    )
    if not spec and not resolved.assay:
        return {
            "ok": False,
            "error": f"unknown dataset {dataset!r}",
            "dataset": dataset,
        }

    prof = (resolved.profile or "main").lower()
    steps: list[dict[str, Any]] = []
    order = 1
    warnings: list[str] = []
    ctx: dict[str, Any] = {
        "dataset": dataset,
        "profile": prof,
        "assay": resolved.assay,
        "out_name": out_name or f"prep_{dataset}",
    }

    owner_mode = str(getattr(getattr(cfg, "execution", None), "mode", "local") or "local")

    def present(path: str) -> bool:
        return _exists(exists, path, mode=owner_mode)

    fragments = str(resolved.extra.get("fragments") or "")
    barcodes = str(resolved.extra.get("barcodes") or "")
    fq1 = str(resolved.extra.get("fastq_r1") or "")
    fq2 = str(resolved.extra.get("fastq_r2") or "")
    bam = str(resolved.bam or "")
    peaks = str(resolved.peaks or "")

    post = str(spec.get("post_process") or resolved.extra.get("post_process") or "")
    if post == "liftover_shareseq_fragments_hg38" and fragments:
        hg38 = hg38_fragments_path(fragments)
        ctx["fragments_hg38"] = hg38
        if present(hg38):
            ctx["fragments"] = hg38
            steps.append(_step(
                order, "liftover_fragments", status="done",
                inputs={"fragments": fragments}, outputs={"fragments": hg38},
                mcp_tool="run_prep", notes="hg38 fragments already present.",
            ))
        else:
            chain = (getattr(cfg, "liftover_hg19_hg38_chain", "") or "").strip()
            if not chain:
                steps.append(_step(
                    order, "liftover_fragments", status="blocked",
                    inputs={"fragments": fragments}, outputs={"fragments": hg38},
                    mcp_tool="run_prep",
                    notes="GM12878 SHARE-seq GEO fragments are hg19.",
                    blocked="set references.liftover_hg19_hg38_chain (path or ensure_references)",
                ))
                warnings.append("liftOver chain path missing in config.")
            else:
                steps.append(_step(
                    order, "liftover_fragments", status="pending",
                    inputs={"fragments": fragments, "liftover_chain": chain},
                    outputs={"fragments": hg38},
                    mcp_tool="run_prep",
                    notes="Lift fragments to hg38 before scATAC pseudo-bulk.",
                ))
                ctx["fragments"] = hg38
        order += 1
        fragments = str(ctx.get("fragments") or fragments)

    if prof == "naked" and _is_fastq(bam):
        r2 = str(resolved.extra.get("bam_r2") or "")
        if r2 and _is_fastq(r2):
            aligned = str(Path(cfg.benchmark_data_dir) / f"{Path(bam).stem}.sorted.bam")
            ctx["bam"] = aligned
            if present(aligned):
                steps.append(_step(
                    order, "bulk_pe_align", status="done",
                    inputs={"fastq_r1": bam, "fastq_r2": r2},
                    outputs={"bam": aligned}, mcp_tool="run_prep",
                ))
            else:
                steps.append(_step(
                    order, "bulk_pe_align", status="pending",
                    inputs={"fastq_r1": bam, "fastq_r2": r2},
                    outputs={"bam": aligned},
                    mcp_tool="run_prep",
                    notes="Paired-end FASTQ → filtered BAM (same driver as deaminase_prep).",
                ))
            order += 1
            bam = aligned
        else:
            steps.append(_step(
                order, "bulk_se_align", status="blocked",
                inputs={"fastq_r1": bam}, outputs={"bam": ""},
                mcp_tool="manual",
                notes="Single-end naked FASTQ (DNase controls) — align externally to hg38 BAM.",
                blocked="no MCP bulk SE align stage; stage sorted BAM under benchmark_data_dir",
            ))
            order += 1
            warnings.append("Naked DNase FASTQ alignment is not automated in MCP yet.")

    if not fq1 and _is_fastq(bam) and prof == "deaminase":
        fq1, fq2 = bam, str(resolved.extra.get("bam_r2") or "")

    ik = infer_input_kind(bam=bam or None, fragments=fragments or None, fastq_r1=fq1 or None)
    ctx["input_kind"] = ik

    chain = plan_prep_chain(
        assay=resolved.assay,
        caller=caller,
        input_kind=ik,
        downsample_pct=downsample_pct,
        downsample_seed=downsample_seed,
        paired_scatac=paired_scatac,
    )
    warnings.extend(chain.get("warnings") or [])

    for st in chain.get("steps") or []:
        stage = st.get("mcp_stage") or ""
        if stage in _SKIP_CHAIN:
            continue
        if stage in ("peaks_optional", "peaks") and peaks and not auto_peaks:
            caller_norm = (caller or "").strip().casefold().replace("_", "-")
            deaminase_access = prof == "deaminase" or caller_norm in (
                "access-atac",
                "accessatac",
            )
            if deaminase_access:
                peak_run = out_name or f"peaks_{dataset}"
                steps.append(_step(
                    order, stage, status="pending",
                    inputs={"bam": ctx.get("bam") or bam},
                    outputs={"peaks": f"{{runs_root}}/{peak_run}/peaks.narrowPeak"},
                    mcp_tool=st.get("mcp_tool") or "run_peak_calling",
                    notes=(
                        "Deaminase / ACCESS-ATAC: MACS2 on the deaminase BAM — do not "
                        "reuse ENCODE bulk ATAC peaks from other catalog rows."
                    ),
                ))
                peaks = ""
                ctx["peaks"] = ""
                order += 1
                continue
            steps.append(_step(
                order, stage, status="skipped",
                inputs={"peaks": peaks}, outputs={"peaks": peaks},
                mcp_tool=st.get("mcp_tool") or "run_peak_calling",
                notes="Using ENCODE/catalog peaks from dataset config.",
            ))
            order += 1
            continue
        if stage == "scatac_pseudobulk":
            mode = "library" if barcodes else "merge-all"
            pseudo_bam = (
                str(Path(prep_run_dir) / "pseudo_bulk.paired.bam")
                if prep_run_dir else ""
            )
            pseudo_inputs = {"fragments": fragments, "barcodes": barcodes, "mode": mode}
            if not fragments:
                steps.append(_step(
                    order, stage, status="blocked",
                    inputs=pseudo_inputs, outputs={"bam": pseudo_bam},
                    mcp_tool="run_scatac_pseudobulk",
                    blocked="fragments file missing — fetch_benchmark_data first",
                ))
            elif mode == "library" and not barcodes:
                steps.append(_step(
                    order, stage, status="blocked",
                    inputs=pseudo_inputs, outputs={"bam": pseudo_bam},
                    mcp_tool="run_scatac_pseudobulk",
                    blocked="library mode needs barcodes — fetch dataset or pass barcodes=",
                ))
            elif pseudo_bam and present(pseudo_bam):
                steps.append(_step(
                    order, stage, status="done",
                    inputs=pseudo_inputs, outputs={"bam": pseudo_bam},
                    mcp_tool="run_scatac_pseudobulk",
                ))
                ctx["bam"] = pseudo_bam
            else:
                steps.append(_step(
                    order, stage, status="pending",
                    inputs=pseudo_inputs, outputs={"bam": pseudo_bam or "pseudo_bulk.paired.bam"},
                    mcp_tool="run_scatac_pseudobulk",
                    notes=st.get("notes") or "",
                ))
                if pseudo_bam:
                    ctx["bam"] = pseudo_bam
            order += 1
            continue
        if stage == "deaminase_prep":
            if not fq1 or not fq2:
                steps.append(_step(
                    order, stage, status="blocked",
                    inputs={"fastq_r1": fq1, "fastq_r2": fq2},
                    outputs={"bam": "filtered.bam"},
                    mcp_tool="run_deaminase_prep",
                    blocked="deaminase FASTQ URLs empty — obtain from FOODIE portal",
                ))
            else:
                steps.append(_step(
                    order, stage, status="pending",
                    inputs={"fastq_r1": fq1, "fastq_r2": fq2},
                    outputs={"bam": "filtered.bam"},
                    mcp_tool="run_deaminase_prep",
                    notes=st.get("notes") or "",
                ))
            order += 1
            continue
        if stage not in _EXECUTABLE_PREP:
            continue
        steps.append(_step(
            order, stage, status="pending",
            inputs={}, outputs={},
            mcp_tool=st.get("mcp_tool") or "run_prep",
            notes=st.get("notes") or "",
        ))
        order += 1

    ctx["bam"] = ctx.get("bam") or bam
    ctx["peaks"] = peaks
    ctx["fragments"] = fragments
    plan: dict[str, Any] = {
        "ok": not any(s["status"] == "blocked" for s in steps),
        "dataset": dataset,
        "resolved": resolved.as_dict(),
        "context": ctx,
        "steps": steps,
        "warnings": warnings,
        "plan_version": 1,
    }
    return finalize_plan(
        plan,
        prep_run_dir=prep_run_dir,
        cfg=cfg,
        spec=spec if isinstance(spec, dict) else None,
        downsample_pct=pct_backend,
    )


def build_prep_submission(
    cfg,
    step: dict[str, Any],
    *,
    run_dir: str,
    dataset: str,
) -> tuple[str, dict[str, Any], dict[str, str]]:
    """Map one plan step to (registry stage, build_prep_spec kwargs, artifacts)."""
    stage = step["stage"]
    inputs = step.get("inputs") or {}
    outputs = step.get("outputs") or {}
    artifacts: dict[str, str] = {}

    if stage == "liftover_fragments":
        pub = outputs.get("fragments") or ""
        extra = {"liftover_chain": inputs.get("liftover_chain", ""),
                 "publish_fragments": pub}
        artifacts["fragments"] = pub or f"{run_dir}/fragments.hg38.tsv.gz"
        return "liftover_fragments", {
            "outdir": run_dir,
            "sample": dataset,
            "fragments": inputs["fragments"],
            "extra": extra,
        }, artifacts

    if stage == "bulk_pe_align":
        pub = outputs.get("bam") or f"{run_dir}/filtered.bam"
        extra = {"publish_bam": pub}
        artifacts["bam"] = pub
        return "deaminase_prep", {
            "outdir": run_dir,
            "sample": dataset,
            "fastq_r1": inputs["fastq_r1"],
            "fastq_r2": inputs["fastq_r2"],
            "extra": extra,
        }, artifacts

    if stage == "deaminase_prep":
        artifacts["bam"] = f"{run_dir}/filtered.bam"
        return "deaminase_prep", {
            "outdir": run_dir,
            "sample": dataset,
            "fastq_r1": inputs["fastq_r1"],
            "fastq_r2": inputs["fastq_r2"],
        }, artifacts

    if stage == "scatac_pseudobulk":
        mode = inputs.get("mode") or "library"
        extra: dict[str, str] = {"mode": mode, "paired_end": "1"}
        if inputs.get("barcodes"):
            extra["barcodes"] = inputs["barcodes"]
        artifacts["bam"] = f"{run_dir}/pseudo_bulk.paired.bam"
        return "scatac_pseudobulk", {
            "outdir": run_dir,
            "sample": dataset,
            "fragments": inputs["fragments"],
            "assay": "scATAC",
            "extra": extra,
        }, artifacts

    raise ValueError(f"Cannot auto-submit prep stage {stage!r}")


def resolve_plan_for_run(
    cfg,
    dataset: str,
    *,
    prep_run_dir: str,
    exists: Mapping[str, bool] | None,
    caller: str | None = None,
    replan: bool = False,
    ex=None,
    **plan_kw: Any,
) -> tuple[dict[str, Any], str]:
    """Load frozen plan from disk or build a new one. Returns (plan, source)."""
    plan_path = f"{prep_run_dir}/{PLAN_FILENAME}"
    state_path = f"{prep_run_dir}/{STATE_FILENAME}"
    if not replan:
        saved = None
        if ex is not None:
            saved = load_plan_via_executor(ex, plan_path)
        if saved is None:
            saved = load_saved_plan(plan_path)
        if saved and saved.get("dataset") == dataset:
            state = (
                load_state_via_executor(ex, state_path) if ex is not None
                else load_saved_state(state_path)
            )
            plan = merge_plan_with_state(saved, state)
            sync_step_statuses_from_disk(plan, exists)
            plan["execution"] = execution_summary(plan, prep_run_dir=prep_run_dir)
            return plan, "saved"
    plan = plan_benchmark_preprocess(
        cfg, dataset, caller=caller, exists=exists, prep_run_dir=prep_run_dir,
        **plan_kw,
    )
    plan["context"]["prep_run_dir"] = prep_run_dir
    plan["execution"] = execution_summary(plan, prep_run_dir=prep_run_dir)
    return plan, "fresh"
