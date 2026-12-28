"""Canonical Q-table layout (Table A row order).

Helpers build ``table_a`` for display and session archives. There is **no** server-side
Q-table draft store on the server. Use ``plan_request`` and the session Q table in chat.. Agents show every ``Q1``–``Q21`` row
in chat before ``plan_request(..., confirm=True)`` and again before
``prepare_run`` / ``submit_job``. ``Q1``–``Q20`` are never renumbered; ``Q21`` is the
appended phenotype-table slot.
"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

# Single definition of Table A row order (matches docs/questionnaire.md).
TABLE_A_ROWS: tuple[dict[str, str], ...] = (
    {"q": "Q1", "topic": "Analysis goal", "asks": "footprint_only | motif | evaluate | GWAS"},
    {"q": "Q2", "topic": "Assay", "asks": "DNase | ATAC | scATAC-seq | deaminase-based assay"},
    {"q": "Q3", "topic": "Motif metric preference", "asks": "annotated | motif_agnostic | both"},
    {"q": "Q4", "topic": "Data source", "asks": "user_paths | encode | SRA | benchmark_template"},
    {"q": "Q5", "topic": "Paths & scATAC prep", "asks": "BAM/peaks/fragments; scATAC Q5b/Q5c when applicable"},
    {"q": "Q6", "topic": "Depth / downsample", "asks": "reads/cells/sites and downsample_pct"},
    {"q": "Q7", "topic": "Runtime", "asks": "local | ssh | slurm"},
    {"q": "Q8", "topic": "Resources", "asks": "cpus, memory, time limits"},
    {
        "q": "Q9",
        "topic": "Priority, caller & genomic range",
        "asks": "Q9 priority → recommend_caller; confirmed registry caller; Q9b chrom scope",
    },
    {"q": "Q10", "topic": "Include evaluate?", "asks": "off by default; metric axis Q10b when on"},
    {"q": "Q11", "topic": "ChIP / evaluate GT", "asks": "ChIP source when evaluate enabled"},
    {"q": "Q12", "topic": "GWAS annotation flank", "asks": "extend_bp for LDSC/g-chromVAR goals"},
    {"q": "Q13", "topic": "Input mode & provenance", "asks": "registry caller vs external evaluate-only"},
    {"q": "Q14", "topic": "Cut-site shift", "asks": "pre_shifted for Tn5 assays"},
    {"q": "Q15", "topic": "TF / motif scope", "asks": "cell_chip | custom list | smoke"},
    {"q": "Q16", "topic": "Peaks source", "asks": "user peaks | MACS2 | internal"},
    {"q": "Q17", "topic": "BAM layout", "asks": "paired-end layout for prep"},
    {"q": "Q18", "topic": "ACCESS-ATAC k-mer bias", "asks": "bias correction strategy"},
    {"q": "Q19", "topic": "Method settings", "asks": "caller-specific defaults from plan_method_config"},
    {"q": "Q20", "topic": "Workdir & directory creation", "asks": "runs_root paths and mkdir approval"},
    {
        "q": "Q21",
        "topic": "Phenotype table and phenotype data",
        "asks": "phenotype table file, or the phenotypes named in the conversation; plus each phenotype's data file",
    },
)

_Q_TABLE_DRAFT: dict[str, Any] = {}


def reset_q_table_draft_for_tests() -> None:
    global _Q_TABLE_DRAFT
    _Q_TABLE_DRAFT = {}


def current_q_table_draft() -> dict[str, Any]:
    return deepcopy(_Q_TABLE_DRAFT)


def merge_q_table_draft(**fields: Any) -> dict[str, Any]:
    """Merge non-None tool arguments into the in-memory Q-table draft (tests only)."""
    global _Q_TABLE_DRAFT
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, dict) and key in _Q_TABLE_DRAFT and isinstance(_Q_TABLE_DRAFT[key], dict):
            _Q_TABLE_DRAFT[key] = {**_Q_TABLE_DRAFT[key], **value}
        else:
            _Q_TABLE_DRAFT[key] = value
    return deepcopy(_Q_TABLE_DRAFT)


def _coerce_q_table_paths(paths: Any) -> dict[str, str]:
    """Normalize the Q5 ``paths`` argument to ``{role: path}``.

    Accepts a dict, a JSON object string, or ``bam=/abs/a.bam,peaks=/abs/p.bed``.
    Without this, nothing can write ``_Q_TABLE_DRAFT["paths"]`` and Q5 stays ``pending``
    forever for ``data_source='user_paths'``, which blocks the whole ledger.
    """
    if not paths:
        return {}
    if isinstance(paths, dict):
        return {str(k): str(v) for k, v in paths.items() if v not in (None, "")}
    text = str(paths).strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError:
            loaded = None
        if isinstance(loaded, dict):
            return {str(k): str(v) for k, v in loaded.items() if v not in (None, "")}
    out: dict[str, str] = {}
    for part in text.replace(";", ",").split(","):
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        key, value = key.strip(), value.strip()
        if key and value:
            out[key] = value
    return out


def _norm_assay(assay: str | None) -> str | None:
    if not assay:
        return None
    a = str(assay).strip().lower().replace("-", "").replace("_", "")
    if a in {"dnase", "dnaseseq"}:
        return "DNase"
    if a in {"atac", "atacseq"}:
        return "ATAC"
    if a in {"scatac", "scatacseq"}:
        return "scATAC"
    if a in {"deaminase", "accessatac"}:
        return "deaminase"
    return str(assay).strip()


def _row_value(q: str, draft: dict[str, Any]) -> tuple[str, str]:
    """Return (value, resolution) for one canonical row."""
    goal = draft.get("goal")
    assay = _norm_assay(draft.get("assay"))
    data_source = draft.get("data_source")
    input_mode = draft.get("input_mode")
    evaluate_on = draft.get("evaluate_enabled")
    if evaluate_on is None and goal:
        evaluate_on = str(goal) in {"footprint_evaluate"} or bool(draft.get("metrics_axis"))

    if q == "Q1":
        if goal:
            return str(goal), "user or recommend_caller path"
        return "pending", "ask Q1"
    if q == "Q2":
        if assay:
            return assay, "user"
        return "pending", "ask Q2"
    if q == "Q3":
        mode = draft.get("motif_mode")
        if mode:
            return str(mode), "user or default from goal"
        if goal and str(goal) == "footprint_only":
            return "not asked", "footprint_only — no motif stage"
        return "pending", "ask Q3 when motif or evaluate matters"
    if q == "Q4":
        if data_source:
            return str(data_source), "user"
        return "pending", "ask Q4"
    if q == "Q5":
        paths = draft.get("paths") or {}
        sc = draft.get("scatac") or {}
        if assay == "scATAC":
            if paths or sc:
                return f"paths={paths!r} scatac={sc!r}", "user paths + Q5b/Q5c"
            return "pending", "scATAC requires fragments and Q5b/Q5c"
        if data_source == "benchmark_template":
            return "benchmark fixture paths", "data_source=benchmark_template"
        if paths:
            return str(paths), "user_paths"
        if data_source == "user_paths":
            return "pending", "ask Q5 paths"
        return "not asked", "non-user_paths — paths from fetch/staging"
    if q == "Q6":
        depth = draft.get("depth")
        if depth:
            return str(depth), "user"
        return "not asked", "optional unless downsample or depth-sensitive caller"
    if q == "Q7":
        runtime = draft.get("runtime") or draft.get("scheduler")
        if runtime:
            return str(runtime), "user or site config"
        return "not asked", "defaults from execution backend"
    if q == "Q8":
        res = draft.get("resources")
        if res:
            return str(res), "user"
        return "not asked", "Slurm/site defaults"
    if q == "Q9":
        priority = draft.get("priority")
        chroms = draft.get("chroms") or draft.get("genome_mode")
        caller = draft.get("caller")
        ext_only = input_mode == "evaluate_external_only"
        parts: list[str] = []
        if priority:
            parts.append(f"priority={priority}")
        if draft.get("priorities"):
            parts.append("priorities=" + ",".join(str(item) for item in draft["priorities"]))
        if draft.get("tradeoffs_ok") is not None:
            parts.append(f"tradeoffs_ok={draft.get('tradeoffs_ok')}")
        if ext_only:
            parts.append("caller=n/a (evaluate_external_only)")
        elif caller:
            basis = draft.get("recommendation_basis") or draft.get("caller_basis")
            if basis:
                parts.append(f"caller={caller} ({basis})")
            else:
                parts.append(f"caller={caller}")
        elif input_mode == "call_with_registry":
            suggested = draft.get("suggested_caller")
            if suggested:
                parts.append(f"caller=pending (suggested={suggested})")
        if chroms:
            parts.append(f"genomic={chroms}")
        elif draft.get("confirm_genome_scope"):
            parts.append("genomic=full")
        if parts:
            if not ext_only and input_mode == "call_with_registry" and not caller:
                return "; ".join(parts), "recommend_caller → user confirms caller"
            return "; ".join(parts), "Q9 + caller + Q9b"
        if draft.get("confirm_genome_scope") or draft.get("genome_mode"):
            geo = str(draft.get("genome_mode") or "full")
            if ext_only:
                return geo, "Q9b only — external evaluate"
            return geo, "plan_genome_scope; ask Q9 priority and caller"
        return "pending", "ask Q9 priority; recommend_caller + confirm caller; Q9b genomic"
    if q == "Q10":
        if evaluate_on:
            axis = draft.get("metrics_axis") or "footprint_auprc"
            return f"on; axis={axis}", "Q10 + Q10b"
        if goal and str(goal) in {"footprint_only", "footprint_motif", "gwas_ldsc", "gwas_gchromvar", "gwas_full"}:
            return "off", "evaluate default off or GWAS-only path"
        return "pending", "ask Q10 (default off)"
    if q == "Q11":
        if not evaluate_on:
            return "not asked", "evaluate off"
        chip = draft.get("chip_bed") or draft.get("chip_source")
        if chip:
            return str(chip), "user or staged ChIP"
        return "pending", "ask Q11 when evaluate on"
    if q == "Q12":
        if goal and str(goal).startswith("gwas_"):
            flank = draft.get("extend_bp", draft.get("gwas_extend_bp", 0))
            return f"extend_bp={flank}", "user confirm fps0 default"
        return "not asked", "not a GWAS goal"
    if q == "Q13":
        parts = []
        if input_mode:
            parts.append(f"input_mode={input_mode}")
        if draft.get("data_provenance"):
            parts.append(f"provenance={draft['data_provenance']}")
        if parts:
            return "; ".join(parts), "prompt_input_mode / provenance"
        return "pending", "ask Q13 before plan_request"
    if q == "Q14":
        if assay in {"ATAC", "scATAC", "deaminase"}:
            ps = draft.get("pre_shifted")
            if ps is not None:
                return str(ps), "plan_cut_shift"
            return "pending", "plan_cut_shift before prepare_run"
        return "not asked", "DNase, or a pseudocutsite-adapted BAM — no Tn5 shift"
    if q == "Q15":
        if draft.get("scope_mode") or draft.get("cell_line") or draft.get("tf_list"):
            return str(draft.get("scope_mode") or draft.get("cell_line") or draft.get("tf_list")), "plan_tf_scope"
        return "not asked", "resolved at plan_tf_scope / prepare_run for motif callers"
    if q == "Q16":
        if draft.get("peaks_source") or draft.get("peaks"):
            return str(draft.get("peaks_source") or draft.get("peaks")), "plan_peaks_source"
        return "not asked", "peaks gate at prepare_run when required"
    if q == "Q17":
        if draft.get("bam_layout"):
            return str(draft["bam_layout"]), "user"
        return "not asked", "prep-specific"
    if q == "Q18":
        if assay == "deaminase" or draft.get("caller") == "ACCESS-ATAC":
            if draft.get("bias_source") or draft.get("bias_strategy"):
                return str(draft.get("bias_source") or draft.get("bias_strategy")), "plan_access_bias"
            return "pending", "ACCESS/deaminase bias gate"
        return "not asked", "not ACCESS/deaminase"
    if q == "Q19":
        if draft.get("method_config"):
            return str(draft["method_config"]), "plan_method_config overrides"
        return "not asked", "defaults via plan_method_config at prepare_run"
    if q == "Q20":
        if draft.get("workdir_confirmed"):
            return str(draft.get("runs_root") or "confirmed"), "plan_workdir"
        return "pending", "plan_workdir before mutating tools"
    if q == "Q21":
        if not (goal and str(goal).startswith("gwas_")):
            return "not asked", "not a GWAS goal"
        table = str(draft.get("phenotype_table") or "").strip()
        data = draft.get("phenotype_data") or []
        if not table or not isinstance(data, list) or not data:
            return "pending", "ask which phenotypes (a file, or named in the conversation) and where their data is"
        from .phenotype_table import format_phenotype_answer

        summary = format_phenotype_answer(table, data)
        if draft.get("phenotype_table_confirmed"):
            return summary, "plan_phenotype_table confirmed"
        return summary, "show the table and data paths; waiting for confirm_phenotype_table"
    return "n/a", "unknown slot"


def tables_from_plan(plan: dict[str, Any] | None) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Table A and Table B filled from one request plan."""
    plan = plan if isinstance(plan, dict) else {}
    params = plan.get("parameters") if isinstance(plan.get("parameters"), dict) else {}
    inputs = plan.get("user_inputs") if isinstance(plan.get("user_inputs"), dict) else {}
    direct = plan.get("direct_inputs") if isinstance(plan.get("direct_inputs"), dict) else {}
    demo = plan.get("demo") if isinstance(plan.get("demo"), dict) else {}
    preparation = plan.get("preparation") if isinstance(plan.get("preparation"), dict) else {}
    input_paths = inputs.get("paths") if isinstance(inputs.get("paths"), dict) else {}
    paths: dict[str, str] = {}
    prep_inputs = preparation.get("inputs") if isinstance(preparation.get("inputs"), dict) else {}
    demo_defaults = demo.get("defaults") if isinstance(demo.get("defaults"), dict) else {}
    for key in ("bam", "peaks", "fragments", "barcodes", "barcode_map", "cell_class", "bedpe"):
        value = (
            params.get(key)
            or direct.get(key)
            or inputs.get(key)
            or input_paths.get(key)
            or prep_inputs.get(key)
            or demo_defaults.get(key)
        )
        if value:
            paths[key] = str(value)
    scatac_mode = (
        params.get("scatac_mode")
        or inputs.get("scatac_mode")
        or preparation.get("aggregation_mode")
        or plan.get("aggregation_mode")
        or demo_defaults.get("mode")
    )
    scatac = {}
    if scatac_mode:
        scatac["mode"] = str(scatac_mode)
    if paths.get("barcodes"):
        scatac["barcodes"] = paths["barcodes"]
    if paths.get("barcode_map"):
        scatac["barcode_map"] = paths["barcode_map"]
    cell_types = (
        params.get("cell_types")
        or inputs.get("cell_types")
        or prep_inputs.get("cell_types")
        or demo_defaults.get("cell_types")
        or plan.get("cell_types")
    )
    if cell_types:
        scatac["cell_types"] = cell_types
    motif_mode = (
        plan.get("motif_mode")
        or params.get("motif_mode")
        or inputs.get("motif_mode")
        or demo.get("motif_mode")
    )
    if not motif_mode and str(plan.get("goal") or "") == "footprint_motif":
        motif_mode = "annotated"
    runs_root = plan.get("runs_root") or inputs.get("runs_root") or plan.get("workdir") or params.get("runs_root")
    draft = {
        "goal": plan.get("goal"),
        "assay": plan.get("assay") or params.get("assay"),
        "data_source": plan.get("data_source"),
        "input_mode": plan.get("input_mode"),
        "caller": plan.get("caller"),
        "paths": paths,
        "scatac": scatac,
        "chroms": params.get("chroms") or inputs.get("chroms") or plan.get("chroms") or params.get("region"),
        "pre_shifted": params.get("pre_shifted", inputs.get("pre_shifted", plan.get("pre_shifted"))),
        "peaks_source": params.get("peaks_source") or inputs.get("peaks_source") or plan.get("peaks_source"),
        "cell_line": params.get("cell_line") or inputs.get("cell_line") or plan.get("cell_line"),
        "tf_list": params.get("tf_list") or inputs.get("tf_list") or plan.get("tf_list") or input_paths.get("tf_list"),
        "method_config": (
            plan.get("method_config")
            or params.get("method_config")
            or inputs.get("method_config")
            or params.get("caller_config")
        ),
        "n_reads": params.get("n_reads") or inputs.get("n_reads") or plan.get("n_reads") or params.get("n_fragments") or inputs.get("n_fragments"),
        "depth": params.get("n_reads") or inputs.get("n_reads") or plan.get("n_reads") or params.get("n_fragments") or inputs.get("n_fragments"),
        "runtime": plan.get("scheduler") or "slurm",
        "priority": plan.get("recommendation_preference") or plan.get("goal_priority") or "balanced",
        "motif_mode": motif_mode,
        "motif_strategy": (
            plan.get("strategy")
            or plan.get("demo_strategy")
            or plan.get("motif_strategy")
            or params.get("strategy")
            or inputs.get("strategy")
            or demo.get("strategy")
        ),
        "workdir_confirmed": bool(runs_root),
        "runs_root": runs_root,
        "scope_mode": params.get("tf_list") or input_paths.get("tf_list") or params.get("cell_line"),
    }
    rows = build_table_a(draft)
    extras = inputs.get("table_b") if isinstance(inputs.get("table_b"), list) else plan.get("table_b")
    table_b = [dict(row) for row in (extras or []) if isinstance(row, dict)]
    return rows, table_b


def question_table_markdown(rows: list[dict[str, str]], *, extra: bool = False) -> str:
    """Markdown for Table A, or Table B when ``extra`` is true."""
    if extra:
        lines = ["| E | Topic | Value | Resolution |", "| --- | --- | --- | --- |"]
        for row in rows:
            lines.append(
                f"| {row.get('e') or ''} | {row.get('topic') or ''} | {row.get('value') or ''} | {row.get('resolution') or ''} |"
            )
        if len(lines) == 2:
            lines.append("|  |  |  | empty |")
        return "\n".join(lines)
    lines = ["| Q | Topic | Value | Resolution |", "| --- | --- | --- | --- |"]
    for row in rows:
        lines.append(
            f"| {row.get('q') or ''} | {row.get('topic') or ''} | {row.get('value') or ''} | {row.get('resolution') or ''} |"
        )
    return "\n".join(lines)


def build_table_a(draft: dict[str, Any] | None = None) -> list[dict[str, str]]:
    data = draft if draft is not None else _Q_TABLE_DRAFT
    rows: list[dict[str, str]] = []
    for spec in TABLE_A_ROWS:
        value, resolution = _row_value(spec["q"], data)
        rows.append({
            "q": spec["q"],
            "topic": spec["topic"],
            "asks": spec["asks"],
            "value": value,
            "resolution": resolution,
        })
    return rows


def _blocking_rows(draft: dict[str, Any], *, phase: str) -> list[str]:
    """Rows that must not stay ``pending`` before confirm."""
    blocked: list[str] = []
    for row in build_table_a(draft):
        q = row["q"]
        if q == "Q21":
            goal = str(draft.get("goal") or "")
            if goal.startswith("gwas_") and not draft.get("phenotype_table_confirmed"):
                blocked.append(q)
            continue
        if row["value"] != "pending":
            continue
        if phase == "questionnaire":
            if q in {"Q1", "Q2", "Q4", "Q13"}:
                blocked.append(q)
            if q == "Q9":
                mode = draft.get("input_mode")
                if mode == "call_with_registry" and not draft.get("caller"):
                    blocked.append(q)
            if q == "Q5" and draft.get("data_source") == "user_paths":
                blocked.append(q)
            if q == "Q5" and _norm_assay(draft.get("assay")) == "scATAC":
                blocked.append(q)
        if phase == "run" and q in {"Q9", "Q20"}:
            blocked.append(q)
    return blocked


def draft_question_table(
    *,
    confirm: bool = False,
    phase: str = "questionnaire",
    table_b: list[dict[str, str]] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Build the full Q1–Q21 table. ``confirm=True`` records user approval."""
    phase = (phase or "questionnaire").strip().lower()
    if phase not in {"questionnaire", "run"}:
        return {"ok": False, "error": "phase must be questionnaire or run"}
    draft = merge_q_table_draft(**fields)
    rows = build_table_a(draft)
    blocked = _blocking_rows(draft, phase=phase)
    extras = list(table_b or draft.get("table_b") or [])
    base: dict[str, Any] = {
        "ok": not blocked,
        "phase": phase,
        "table_a": rows,
        "table_b": extras,
        "q_table_draft": draft,
        "blocked_slots": blocked,
        "questionnaire": "docs/questionnaire.md",
        "presentation": (
            "Naming a caller does not confirm the plan. The complete plan includes "
            "the unconfirmed plan, downloads_and_prep, the time reference, the Q question "
            "table, and the E question table. Environment setup and preprocessing are "
            "two different major steps. List only steps that will run. A finished or "
            "skipped step is not listed. Show Table A (all Q1–Q21 rows; use not asked "
            "with reason where applicable) and Table B (every E row, or an empty table) "
            "on every run, demo or not, before the user decides. "
            "The user then confirms execution or requests a change. A change is not confirmation. "
            "User must confirm that complete plan in this turn before confirm=True. "
            "Table B: E-numbers are per-session only; cite only MCP tool paths under "
            "runs_root / benchmark_data or user-supplied paths."
        ),
    }
    if blocked:
        base["needs_confirmation"] = True
        base["confirmed"] = False
        base["next"] = (
            f"Fill the canonical-table slots that are still pending: {', '.join(blocked)}. "
            "Show the whole table to the user and continue only after it is confirmed in this turn (phase='"
            + phase
            + "')."
        )
        return base
    if not confirm:
        base["needs_confirmation"] = True
        base["confirmed"] = False
        base["next"] = (
            "Show table_a (every Q1–Q21 row) and table_b. "
            "The user then confirms execution or requests a change. A change is not confirmation. "
            f"Continue plan_request / the gates after the user confirms that complete plan in this turn (phase='{phase}')."
        )
        return base

    if phase == "questionnaire":
        base["next"] = "plan_request can show setup_steps; setup still requires plan_request(confirm=True)."
    else:
        base["next"] = "prepare_run / submit_job can continue (the other gates still apply)."
    base["needs_confirmation"] = False
    base["confirmed"] = True
    return base
