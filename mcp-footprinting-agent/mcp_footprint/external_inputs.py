"""User-provided raw data and external caller outputs (BED / track) — plan gates for agents."""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import Any, Callable

from .executor import is_safe_path

from .evaluate_mpbs import EVALUATE_METRIC_CHOICES, explain_evaluate_vs_mpbs
from .runs import (
    ANNOTATIONS_NAME,
    SCORED_BED_NAME,
    evaluate_filter_defaults_for_caller,
    motif_stage_for_caller,
    native_label_mode_for_caller,
)

INPUT_MODES: dict[str, dict[str, Any]] = {
    "call_with_registry": {
        "label_zh": "Run a registry footprint caller on raw inputs (prepare_run)",
        "label_en": "Run a registry footprint caller on raw inputs (prepare_run)",
        "explanation_zh": "Run a registry footprint method on the alignment or fragments and write a new footprint BED.",
        "judgment_zh": "Choose this when there is no footprint result yet, or a different method should be rerun. Assay, goal, and recommendation preference are asked next.",
        "primary_tools": [
            "recommend_caller",
            "prompt_fixed_choice",
            "check_run_readiness",
            "prepare_run",
            "submit_job",
        ],
        "requires": ["bam or scATAC fragments (+ annotation policy)", "peaks when caller requires"],
    },
    "evaluate_external_only": {
        "label_zh": "Skip calling; evaluate user-supplied footprint BED and/or track",
        "label_en": "Skip calling; evaluate user-supplied footprint BED and/or track",
        "explanation_zh": "Do not call again. Use an existing footprint BED or track for motif annotation, evaluate, or peak MPBS.",
        "judgment_zh": "Choose this when the BED or track is already on the execution host. Do not call prepare_run and do not recommend a caller.",
        "primary_tools": [
            "prompt_input_mode",
            "prompt_fixed_choice",
            "assess_external_footprint",
            "check_external_evaluate_readiness",
            "plan_external_evaluate",
            "run_downstream",
        ],
        "requires": ["footprint_bed and/or calling_track", "peaks for mpbs_peak or peak filters"],
    },
}

DATA_PROVENANCE: dict[str, dict[str, Any]] = {
    "user_paths": {
        "label_zh": "User-supplied absolute paths on the execution host",
        "label_en": "User-supplied absolute paths on the execution host",
        "explanation_zh": "The BAM, peaks, or fragments are already on the execution host. Use the absolute path the user gave.",
        "judgment_zh": "Choose this when the user has named the file location. The path must be on the execution host, not a relative path from this conversation.",
    },
    "encode_search": {
        "label_zh": "Agent searches ENCODE",
        "label_en": "Agent searches ENCODE",
        "explanation_zh": "Search ENCODE by cell line and assay, then download the alignment or peak file.",
        "judgment_zh": "Choose this when there is no local file but the cell line and assay are known. Download waits until the plan is confirmed.",
    },
    "sra_search": {
        "label_zh": "Agent searches SRA",
        "label_en": "Agent searches SRA",
        "explanation_zh": "Search SRA by accession or study, then obtain the sequencing data.",
        "judgment_zh": "Choose this when there is an SRA accession and no BAM yet. This is usually longer than reusing an ENCODE alignment.",
    },
    "benchmark_template": {
        "label_zh": "Explicit choice only: fetch the benchmark specimen BAM/peaks",
        "label_en": "Explicit choice only: fetch the benchmark specimen BAM/peaks",
        "explanation_zh": "Use the K562 or GM12878 example in the repository to try the workflow.",
        "judgment_zh": "Choose this only when the user explicitly wants the example data. Do not use it as the default source when a path is missing.",
    },
}

_TRACK_SUFFIXES = (".wig", ".bw", ".bigwig", ".bigWig", ".bedGraph", ".bedgraph")
_BED_TRACK_PATTERNS = (
    "*calling_signal.wig",
    "*Footprints.wig",
    "*.wig",
    "*.bw",
    "*.bigwig",
    "*.bigWig",
)


def prompt_input_mode() -> dict[str, Any]:
    """Ask whether to run a registry caller or only evaluate external outputs."""
    return {
        "ok": True,
        "must_ask_first": True,
        "question_zh": "Run a registry caller on raw data, or evaluate your existing footprint BED/track?",
        "question_en": "Run a registry caller on raw data, or evaluate your existing footprint BED/track?",
        "options": [{"id": k, **v} for k, v in INPUT_MODES.items()],
        "q_table_field": "input_mode",
        "allowed_values": list(INPUT_MODES.keys()),
        "default_if_unclear": None,
        "present": (
            "Show question_en and every option's label_en, explanation_zh, and judgment_zh. The text is English. Do not omit the judgment and do not pre-select an option."
        ),
        "judgment_zh": "Do not call again when a footprint file already exists. Call again only from a raw BAM, fragments, or peaks.",
        "note_zh": "When evaluate_external_only is chosen, do not call prepare_run. Use assess_external_footprint, then run_downstream.",
    }


def prompt_data_provenance() -> dict[str, Any]:
    """Ask where raw inputs (BAM/peaks/fragments) come from."""
    return {
        "ok": True,
        "must_ask_when": "input_mode=call_with_registry or user supplies raw paths",
        "question_zh": "Where do raw inputs come from?",
        "question_en": "Where do raw inputs come from?",
        "options": [{"id": k, **v} for k, v in DATA_PROVENANCE.items()],
        "q_table_field": "data_source",
        "allowed_values": list(DATA_PROVENANCE.keys()),
        "default_if_unclear": None,
        "default_if_no_paths": None,
        "present": (
            "Show question_en and every option's label_en, explanation_zh, and judgment_zh. The text is English. Do not omit the judgment and do not pre-select an option."
        ),
        "judgment_zh": (
            "When the user already gave a BAM, peaks, or fragments, record user_paths and do not ask again. "
            "When no path was given, ask for the source first. Do not write benchmark_template or a genome as the default data_source."
        ),
        "note_zh": (
            "When there is no BAM, peaks, or fragments and the user has not chosen data_source, ask for the source first. "
            "Do not write benchmark_template or hg38 as a default. Setup fetches the example only after the user explicitly chooses benchmark_template. "
            "For deaminase, ACCESS-ATAC, and scATAC, do not pass ENCODE bulk ATAC peaks (ENCFF346CZA / ENCFF855PCP) straight to prepare_run. "
            "Call plan_peaks_source first. After the user confirms peaks_source=macs2, run run_peak_calling or scATAC call_peaks=1."
        ),
    }


def _parse_bed_rows(lines: list[str], *, max_rows: int = 500) -> dict[str, Any]:
    rows: list[list[str]] = []
    skipped = 0
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("track") or line.startswith("browser"):
            skipped += 1
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            skipped += 1
            continue
        rows.append(parts)
        if len(rows) >= max_rows:
            break
    if not rows:
        return {
            "n_rows": 0,
            "skipped_lines": skipped,
            "n_cols_min": 0,
            "n_cols_max": 0,
            "col4_nonempty_frac": 0.0,
            "col5_numeric_frac": 0.0,
            "issues": ["no_data_rows"],
        }
    ncols = [len(r) for r in rows]
    col4_ok = 0
    col5_ok = 0
    for r in rows:
        if len(r) >= 4 and str(r[3]).strip() not in ("", ".", "-"):
            col4_ok += 1
        if len(r) >= 5:
            try:
                float(r[4])
                col5_ok += 1
            except ValueError:
                pass
    n = len(rows)
    issues: list[str] = []
    if max(ncols) < 3:
        issues.append("bed_needs_at_least_3_columns")
    return {
        "n_rows": n,
        "skipped_lines": skipped,
        "n_cols_min": min(ncols),
        "n_cols_max": max(ncols),
        "col4_nonempty_frac": col4_ok / n,
        "col5_numeric_frac": col5_ok / n,
        "issues": issues,
    }


def _parent_dir(path: str) -> str:
    return str(Path(path).parent).rstrip("/")


def _in_bed_directory(bed_path: str, candidate: str) -> bool:
    parent = _parent_dir(bed_path)
    text = str(candidate or "").strip()
    return bool(parent) and text.startswith(parent + "/")


def probe_footprint_bed_neighbors(executor: Any, bed_path: str) -> dict[str, Any]:
    """Score tracks and summary beside ``bed_path`` on the execution backend.

    Uses ``executor.list_regular_files`` and ``executor.read_file``. The MCP
    client's filesystem is not consulted.
    """
    parent = _parent_dir(bed_path)
    listing_error: str | None = None
    sibling_files: list[str] = []
    if not is_safe_path(parent):
        listing_error = f"refusing to list unsafe parent directory: {parent}"
    else:
        listed = executor.list_regular_files(parent)
        for line in (listed.stdout or "").splitlines():
            path = line.strip()
            if path and is_safe_path(path):
                sibling_files.append(path)
        if not listed.ok and not sibling_files:
            detail = (listed.stderr or listed.stdout or "find failed").strip()
            listing_error = (
                f"could not list footprint directory on the execution host: "
                f"{parent} ({detail})"
            )
    summary = _score_summary_from_host_listing(executor, bed_path, sibling_files)
    return {
        "sibling_files": sibling_files,
        "score_summary": summary,
        "listing_error": listing_error,
    }


def _parse_score_summary(path: str, text: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(text)
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    if isinstance(payload, dict):
        return {"path": path, "score": payload.get("score")}
    return None


def _summary_basename_candidates(bed_path: str) -> set[str]:
    stem = Path(bed_path).stem
    return {"footprints.summary.json", f"{stem}.summary.json"}


def _score_summary_from_host_listing(
    executor: Any,
    bed_path: str,
    files: list[str],
) -> dict[str, Any] | None:
    wanted = _summary_basename_candidates(bed_path)
    for path in files:
        if not _in_bed_directory(bed_path, path):
            continue
        if path.rsplit("/", 1)[-1] not in wanted:
            continue
        res = executor.read_file(path, max_bytes=65536)
        if not res.ok or not res.stdout:
            continue
        parsed = _parse_score_summary(path, res.stdout)
        if parsed is not None:
            return parsed
    return None


def score_tracks_near(
    bed_path: str,
    explicit_track: str | None,
    *,
    host_files: list[str] | None,
) -> list[str]:
    """Neighboring score tracks for ``bed_path``.

    ``host_files`` is the execution-host listing. When it is not ``None``,
    including an empty list, local ``Path.glob`` is not used.
    """
    if host_files is not None:
        return _tracks_from_host_listing(bed_path, explicit_track, host_files)
    return _tracks_near_local_filesystem(bed_path, explicit_track)


def _tracks_from_host_listing(
    bed_path: str,
    explicit_track: str | None,
    files: list[str],
) -> list[str]:
    found: list[str] = []
    if explicit_track:
        found.append(explicit_track)
    seen = set(found)
    names_in_dir = {
        path.rsplit("/", 1)[-1]: path
        for path in files
        if _in_bed_directory(bed_path, path)
    }
    for pat in _BED_TRACK_PATTERNS:
        for name in sorted(names_in_dir):
            if not fnmatch.fnmatch(name, pat):
                continue
            path = names_in_dir[name]
            if path in seen:
                continue
            seen.add(path)
            found.append(path)
    out: list[str] = []
    for item in found:
        if item not in out:
            out.append(item)
    return out


def _tracks_near_local_filesystem(bed_path: str, explicit_track: str | None) -> list[str]:
    found: list[str] = []
    if explicit_track:
        found.append(explicit_track)
    bed = Path(bed_path)
    root = bed.parent
    if not root.is_dir():
        return found
    seen: set[str] = set()
    for pat in _BED_TRACK_PATTERNS:
        for p in sorted(root.glob(pat)):
            if p.is_file():
                s = str(p.resolve())
                if s not in seen:
                    seen.add(s)
                    found.append(s)
    out: list[str] = []
    for p in found:
        if p not in out:
            out.append(p)
    return out


def _score_summary_hint(bed_path: str) -> dict[str, Any] | None:
    bed = Path(bed_path)
    stem = bed.stem
    directory = bed.parent
    candidates = [
        directory / "footprints.summary.json",
        directory / f"{stem}.summary.json",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            return {"path": str(path), "score": payload.get("score")}
    return None


def _resolve_motif_stage(
    *,
    annotations: str | None,
    col4_has_tf_labels: bool | None,
    bed_profile: dict[str, Any],
    caller_alias: str | None,
) -> tuple[str, str, list[str]]:
    """Return (motif_stage, rationale, questions)."""
    questions: list[str] = []
    if annotations:
        return "skip_motif", "annotations already supplied", questions
    if caller_alias:
        stage = motif_stage_for_caller(caller_alias)
        if stage == "motif_import":
            return stage, f"caller_alias={caller_alias} uses native col4 labels (motif_import)", questions
        return stage, f"caller_alias={caller_alias} → FIMO motif stage", questions

    frac = float(bed_profile.get("col4_nonempty_frac") or 0)
    if col4_has_tf_labels is True:
        return "motif_import", "user confirmed col4 TF/motif labels", questions
    if col4_has_tf_labels is False:
        return "motif", "user confirmed no col4 labels — FIMO∩ motif stage", questions
    if frac >= 0.5:
        questions.append(
            "col4_has_tf_labels: BED column 4 looks like TF/motif labels (at least 50% of rows are non-empty). "
            "Use motif_import and skip a second FIMO?"
        )
        return "motif_import?", "col4 often populated — confirm motif_import vs motif", questions
    if frac >= 0.1:
        questions.append(
            "col4_has_tf_labels: some rows have column 4 content. Confirm whether those are TF labels or placeholders."
        )
    return "motif", "default FIMO∩ motif stage (motif-agnostic caller output)", questions


def assess_external_footprint(
    *,
    footprint_bed: str,
    peaks: str | None = None,
    calling_track: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    annotations: str | None = None,
    metrics_axis: str = "footprint_auprc",
    col4_has_tf_labels: bool | None = None,
    caller_alias: str | None = None,
    genome: str | None = None,
    exists: dict[str, bool] | None = None,
    bed_text: str | None = None,
    bed_neighbors: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate external footprint BED/track inputs and list agent↔user questions.

    When ``bed_neighbors`` is set, score-track discovery and summary metadata use
    the execution-host listing in that payload. An empty ``sibling_files`` list
    means the directory was listed on that host and had no matching files; the
    MCP client filesystem is not searched. When ``exists`` is set without
    ``bed_neighbors``, automatic discovery uses an empty host listing so remote
    paths do not fall back to local ``Path`` operations.
    """
    axis = (metrics_axis or "footprint_auprc").strip().lower()
    if axis not in EVALUATE_METRIC_CHOICES:
        axis = "footprint_auprc"

    blockers: list[str] = []
    warnings: list[str] = []
    questions: list[str] = []

    if not footprint_bed or not str(footprint_bed).startswith("/"):
        blockers.append("footprint_bed must be an absolute path on the execution host")

    path_ok = exists.get(footprint_bed, False) if exists is not None else Path(footprint_bed).is_file()
    if exists is not None and footprint_bed in exists and not exists[footprint_bed]:
        blockers.append(f"footprint_bed missing: {footprint_bed}")
    elif exists is None and footprint_bed and not path_ok:
        blockers.append(f"footprint_bed not found locally (probe execution host): {footprint_bed}")

    lines: list[str] = []
    if bed_text:
        lines = bed_text.splitlines()
    elif path_ok and exists is None:
        try:
            with open(footprint_bed, encoding="utf-8", errors="replace") as fh:
                lines = fh.readlines()[:500]
        except OSError as exc:
            warnings.append(f"could not read footprint_bed sample: {exc}")

    bed_profile = _parse_bed_rows(lines) if lines else {"n_rows": 0, "issues": ["bed_not_sampled"]}
    if bed_profile.get("n_rows", 0) == 0 and path_ok:
        warnings.append("footprint_bed has no parseable data rows in the sample (empty or header-only?)")
    if bed_profile.get("col5_numeric_frac", 0) == 0 and bed_profile.get("n_rows", 0) > 0:
        warnings.append(
            "no numeric column-5 scores in sample — global/per-TF AUPRC ranking may be weak; "
            "peak MPBS can still use a wig/bigWig if provided"
        )

    if bed_neighbors is not None:
        host_files = list(bed_neighbors.get("sibling_files") or [])
        listing_error = bed_neighbors.get("listing_error")
        summary_hint = bed_neighbors.get("score_summary")
    elif exists is not None:
        host_files = []
        listing_error = None
        summary_hint = None
    else:
        host_files = None
        listing_error = None
        summary_hint = None

    tracks = score_tracks_near(footprint_bed, calling_track, host_files=host_files)
    if listing_error:
        warnings.append(str(listing_error))
    if calling_track and exists is not None and not exists.get(calling_track, False):
        blockers.append(f"calling_track missing: {calling_track}")
    track_candidates = tracks

    if axis in ("mpbs_peak", "both") and not peaks:
        blockers.append("peaks BED required for metrics_axis mpbs_peak or both")
    if peaks and exists is not None and peaks in exists and not exists[peaks]:
        blockers.append(f"peaks missing: {peaks}")
    if chip_bed and exists is not None and chip_bed in exists and not exists[chip_bed]:
        blockers.append(f"chip_bed missing: {chip_bed}")
    if not chip_bed:
        questions.append("chip_bed: evaluate needs ChIP ground truth (column 4 is the TF name). Give a path, or a cell_line to use the benchmark default.")

    if axis in ("footprint_auprc", "both") and not annotations:
        motif_stage, motif_rationale, motif_q = _resolve_motif_stage(
            annotations=annotations,
            col4_has_tf_labels=col4_has_tf_labels,
            bed_profile=bed_profile,
            caller_alias=caller_alias,
        )
    else:
        motif_stage, motif_rationale, motif_q = "skip_motif", "annotations provided", []
    questions.extend(motif_q)

    if caller_alias is None and bed_profile.get("col5_numeric_frac", 0) > 0:
        questions.append(
            "caller_alias: if this result comes from a known tool such as Wellington or RGT-HINT, name it so the score direction matches the evaluate filter. "
            "An unknown tool can be left blank. Say whether a larger column 5 is stronger or weaker."
        )

    if axis == "mpbs_peak" and not track_candidates and bed_profile.get("col5_numeric_frac", 0) == 0:
        warnings.append(
            "mpbs_peak: no wig/bigWig near footprint_bed and no BED scores — MPBS may fall back to presence-only"
        )

    if summary_hint is None and host_files is None and path_ok:
        summary_hint = _score_summary_hint(footprint_bed)

    return {
        "ok": not blockers,
        "input_mode": "evaluate_external_only",
        "genome": (genome or "").strip() or None,
        "metrics_axis": axis,
        "footprint_bed": footprint_bed,
        "peaks": peaks,
        "calling_track": calling_track,
        "track_candidates": track_candidates,
        "chip_bed": chip_bed,
        "tf_list": tf_list,
        "annotations": annotations,
        "caller_alias": caller_alias,
        "bed_profile": bed_profile,
        "score_summary": summary_hint,
        "motif_stage_proposed": motif_stage,
        "motif_stage_rationale": motif_rationale,
        "label_mode": native_label_mode_for_caller(caller_alias or "") if caller_alias else None,
        "evaluate_filters": evaluate_filter_defaults_for_caller(caller_alias or ""),
        "blockers": blockers,
        "warnings": warnings,
        "questions_for_user": questions,
        "distinction": explain_evaluate_vs_mpbs(),
    }


def plan_external_evaluate_workflow(
    *,
    out_name: str,
    footprint_bed: str,
    peaks: str | None = None,
    calling_track: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    annotations: str | None = None,
    metrics_axis: str = "footprint_auprc",
    motif_stage: str | None = None,
    caller_alias: str | None = None,
    col4_has_tf_labels: bool | None = None,
    assess: dict[str, Any] | None = None,
    genome: str | None = None,
) -> dict[str, Any]:
    """Ordered MCP run_downstream steps for external BED/track evaluate."""
    assessment = assess or assess_external_footprint(
        footprint_bed=footprint_bed,
        peaks=peaks,
        calling_track=calling_track,
        chip_bed=chip_bed,
        tf_list=tf_list,
        annotations=annotations,
        metrics_axis=metrics_axis,
        col4_has_tf_labels=col4_has_tf_labels,
        caller_alias=caller_alias,
    )
    if not assessment.get("ok"):
        return {"ok": False, "error": "assess_external_footprint failed", **assessment}

    stage = motif_stage or str(assessment.get("motif_stage_proposed") or "motif")
    if stage.endswith("?"):
        return {
            "ok": False,
            "error": "motif stage not confirmed",
            "motif_stage_proposed": stage,
            "questions_for_user": assessment.get("questions_for_user") or [],
        }

    axis = assessment["metrics_axis"]
    run_dir = out_name
    motif_dir = f"{{runs_root}}/{run_dir}/motif"
    steps: list[dict[str, Any]] = []

    scored_bed = footprint_bed
    ann = annotations
    if stage == "skip_motif":
        scored_bed = footprint_bed
    elif stage == "motif_import":
        steps.append({
            "order": 1,
            "stage": "motif_import",
            "tool": "run_downstream",
            "out_name": f"{run_dir}_motif_import",
            "args": {
                "footprint_bed": footprint_bed,
                "tf_list": tf_list or "{references.tf_list}",
                "extra": {"caller": caller_alias or "external", "label_mode": assessment.get("label_mode") or "motif"},
            },
            "outputs": {SCORED_BED_NAME: f".../{SCORED_BED_NAME}", ANNOTATIONS_NAME: f".../{ANNOTATIONS_NAME}"},
        })
        scored_bed = f"<motif_import_outdir>/{SCORED_BED_NAME}"
        ann = f"<motif_import_outdir>/{ANNOTATIONS_NAME}"
    else:
        steps.append({
            "order": 1,
            "stage": "motif",
            "tool": "run_downstream",
            "out_name": f"{run_dir}_motif",
            "args": {
                "footprint_bed": footprint_bed,
                "tf_list": tf_list or "{references.tf_list}",
                "extra": {"caller": caller_alias or "external"},
            },
            "outputs": {SCORED_BED_NAME: f".../{SCORED_BED_NAME}", ANNOTATIONS_NAME: f".../{ANNOTATIONS_NAME}"},
        })
        scored_bed = f"<motif_outdir>/{SCORED_BED_NAME}"
        ann = f"<motif_outdir>/{ANNOTATIONS_NAME}"

    if axis in ("footprint_auprc", "both"):
        ev_extra: dict[str, str] = {}
        if caller_alias:
            ev_extra["caller"] = caller_alias
        flt = assessment.get("evaluate_filters") or {}
        if flt.get("filter_peaks") and peaks:
            ev_extra["filter_peaks"] = peaks
        if flt.get("min_score") is not None:
            ev_extra["min_score"] = str(flt["min_score"])
        steps.append({
            "order": 2,
            "stage": "evaluate",
            "tool": "run_downstream",
            "out_name": f"{run_dir}_evaluate",
            "args": {
                "footprint_bed": scored_bed,
                "chip_bed": chip_bed or "{references.chip_bed}",
                "annotations": ann,
                "peaks": peaks,
                "extra": ev_extra,
            },
            "artifact": "metrics.json",
        })

    if axis in ("mpbs_peak", "both"):
        steps.append({
            "order": 3,
            "stage": "mpbs_peak",
            "tool": "run_downstream",
            "out_name": f"{run_dir}_mpbs_peak",
            "args": {
                "footprint_bed": footprint_bed,
                "peaks": peaks,
                "chip_bed": chip_bed or "{references.chip_bed}",
                "tf_list": tf_list or "{references.tf_list}",
                "extra": {"caller": caller_alias or "external", "sample": out_name},
            },
            "artifact": "metrics.json",
            "note": "Place calling_track wig/bigWig beside footprint_bed or pass via run_dir; MPBS prefers track over BED col5.",
        })

    if genome:
        for step in steps:
            args = step.setdefault("args", {})
            args["genome"] = genome
            extra = dict(args.get("extra") or {})
            extra["genome"] = genome
            args["extra"] = extra

    return {
        "ok": True,
        "out_name": out_name,
        "input_mode": "evaluate_external_only",
        "genome": genome,
        "metrics_axis": axis,
        "motif_stage": stage,
        "steps": steps,
        "do_not_call": ["prepare_run", "submit_job (caller)"],
        "prerequisite_tools": [
            "prompt_evaluate_metric_choice",
            "assess_external_footprint",
            "check_external_evaluate_readiness",
        ],
        "assessment_summary": {
            "bed_profile": assessment.get("bed_profile"),
            "track_candidates": assessment.get("track_candidates"),
            "warnings": assessment.get("warnings"),
        },
    }


def check_external_evaluate_readiness(
    cfg: Any,
    *,
    footprint_bed: str,
    peaks: str | None = None,
    calling_track: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    fimo_root: str | None = None,
    metrics_axis: str = "footprint_auprc",
    genome: str | None = None,
    exists: dict[str, bool] | None = None,
    probe_images: bool = False,
    image_exists: Callable[[str], bool] | None = None,
    bed_neighbors: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Preflight references for external evaluate (no registry caller)."""
    assess = assess_external_footprint(
        footprint_bed=footprint_bed,
        peaks=peaks,
        calling_track=calling_track,
        chip_bed=chip_bed,
        tf_list=tf_list,
        metrics_axis=metrics_axis,
        genome=genome,
        exists=exists,
        bed_neighbors=bed_neighbors,
    )
    next_steps: list[dict[str, str]] = []
    missing: list[str] = []

    from .fs_owner import bind_exists

    probe = bind_exists(cfg, exists)
    fimo = fimo_root or getattr(cfg, "fimo_root", "") or ""
    paths_to_check = [footprint_bed, peaks, calling_track, chip_bed, tf_list, fimo]
    for p in paths_to_check:
        if not p or not str(p).startswith("/"):
            continue
        if probe(p):
            continue
        missing.append(p)
        if p == fimo:
            next_steps.append({"tool": "ensure_references", "reason": "FIMO root missing for motif/evaluate"})

    if not chip_bed:
        next_steps.append({"tool": "prompt_user", "reason": "resolve chip_bed before run_downstream(evaluate)"})
    if metrics_axis in ("footprint_auprc", "both"):
        next_steps.insert(0, {
            "tool": "plan_evaluate_ground_truth",
            "reason": "plan/stage Reference Set GT (or user cache_root) before evaluate — no fetch at evaluate time",
        })

    if probe_images and image_exists:
        from .runs import load_analyses, resolve_image

        analyses = load_analyses()
        for stage in ("motif", "evaluate", "mpbs_peak"):
            if stage == "motif" and assess.get("motif_stage_proposed") == "skip_motif":
                continue
            if stage == "evaluate" and metrics_axis not in ("footprint_auprc", "both"):
                continue
            if stage == "mpbs_peak" and metrics_axis not in ("mpbs_peak", "both"):
                continue
            cont = (analyses.get(stage) or {}).get("container") or {}
            img, _ = resolve_image(cfg, cont)
            if img and not image_exists(img):
                missing.append(img)
                next_steps.append({"tool": "check_images", "reason": f"missing image for stage {stage}"})

    ok = assess.get("ok") and not missing
    return {
        "ok": ok,
        "input_mode": "evaluate_external_only",
        "genome": genome,
        "metrics_axis": metrics_axis,
        "fimo_root": fimo,
        "missing_paths": missing,
        "assess": assess,
        "next_steps": next_steps,
        "blockers": list(assess.get("blockers") or []) + ([f"missing: {m}" for m in missing] if missing else []),
    }


def plan_external_evaluate_gate(
    *,
    confirm_external_evaluate: bool,
    confirm_metrics_axis: bool,
    metrics_axis: str,
    assessment_ok: bool,
    unanswered_questions: list[str] | None = None,
) -> dict[str, Any] | None:
    """Return a prepare_run-style gate payload when external evaluate is not confirmed."""
    if not confirm_external_evaluate:
        return {
            "ok": False,
            "error": "external evaluate not confirmed",
            "gate": "confirm_external_evaluate",
            "message_zh": "The user has not confirmed using the supplied footprint BED or track for benchmark evaluate.",
            "message_en": "Set confirm_external_evaluate=True after the user approves external evaluate.",
            "call_first": ["prompt_input_mode", "assess_external_footprint", "prompt_evaluate_metric_choice"],
        }
    if not confirm_metrics_axis:
        return {
            "ok": False,
            "error": "evaluate metric choice not confirmed",
            "gate": "confirm_metrics_axis",
            "call_first": ["prompt_evaluate_metric_choice"],
        }
    if not assessment_ok:
        return {"ok": False, "error": "assess_external_footprint has blockers", "gate": "assess"}
    if unanswered_questions:
        return {
            "ok": False,
            "error": "unanswered questions for user",
            "gate": "user_questions",
            "questions_for_user": unanswered_questions,
        }
    return None
