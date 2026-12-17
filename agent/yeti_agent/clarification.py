"""Pause a workflow when a required user value is missing, then resume it.

The agent asks one natural-language question and waits. It does not invent a
value, and it does not report that pause as an execution failure. Values already
in the conversation, earlier answers, or successful MCP results are reused.
A default is applied only when this workflow already documents one.
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

# Longer names first so a qualified alias wins over the token inside it.
CALLERS: tuple[str, ...] = tuple(sorted((
    "HINT",
    "RGT-HINT",
    "RGT_HINT",
    "rgt-hint",
    "rgt_hint",
    "TOBIAS",
    "Wellington",
    "DNase2TF",
    "Neph",
    "Footprint-tools",
    "ChromBPNet",
    "ACCESS-ATAC",
    "scPrinter-seq2PRINT",
    "scPrinter-PRINT",
    "seq2PRINT",
    "PRINT",
    "scPrinter",
    "scprinter",
    "PIQ",
    "CENTIPEDE",
    "BinDNase",
    "MILLIPEDE",
    "msCentipede",
    "FLR",
    "TRAIL",
    "TraceBIND",
), key=len, reverse=True))

def canonical_caller_id(name: str | None) -> str:
    """Registry id. Display names and historical spellings are not stored."""
    text = str(name or "").strip()
    if not text:
        return ""
    try:
        from mcp_footprint.method_identity import canonical_method_id
    except ImportError:
        root = Path(__file__).resolve().parents[2] / "mcp-footprinting-agent"
        sys.path.insert(0, str(root))
        from mcp_footprint.method_identity import canonical_method_id
    return canonical_method_id(text) or text


def caller_display_name(name: str | None) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    try:
        from mcp_footprint.method_identity import display_name
    except ImportError:
        root = Path(__file__).resolve().parents[2] / "mcp-footprinting-agent"
        sys.path.insert(0, str(root))
        from mcp_footprint.method_identity import display_name
    return display_name(text)


def callers_mentioned(text: str) -> list[str]:
    """Caller names stated in ``text``.

    A longer alias hides the shorter token it contains, so ``RGT-HINT`` is one
    caller rather than both ``RGT-HINT`` and ``HINT``.
    """
    found = [name for name in CALLERS if re.search(rf"\b{re.escape(name)}\b", text or "")]
    return [
        name for name in found
        if not any(name != other and name.lower() in other.lower() for other in found)
    ]


# Read from the library. Never ask the user for these.
COMPUTED_NOT_ASKED = frozenset({"n_reads", "n_fragments", "n_barcodes"})

# Successful tool results may fill these. `caller` is excluded: a recommendation
# is not a user decision.
HARVEST_KEYS = frozenset({
    "assay",
    "bam",
    "peaks",
    "fragments",
    "genome",
    "job_id",
    "run_dir",
    "out_name",
    "data_source",
    "motif_db",
    "chip_bed",
    "tf",
})

PATH_PARAMS = frozenset({
    "bam", "peaks", "fragments", "motif_db", "chip_bed", "genome_fasta",
})

# Tools that submit work, write files, download, install, or store session state.
# Membership is the tool's own behavior. A similar name is not enough.
_EFFECTFUL_TOOLS = frozenset({
    "record_agent_session",
    "register_custom_method",
    "unregister_custom_method",
    "plan_request",
    "plan_workdir",
    "plan_phenotype_table",
    "plan_annotation_groups",
    "plan_benchmark_preprocess",
    "plan_gwas_trait_scope",
    "plan_autonomous_workflow",
    "plan_setup_environment",
    "prepare_run",
    "submit_job",
    "submit_code",
    "submit_local_script",
    "submit_remote_slurm_job",
    "run_downstream",
    "run_ldsc",
    "run_finemapping",
    "run_gchromvar",
    "run_gwas",
    "run_gwas_trait_scope",
    "run_peak_calling",
    "run_pseudocutsite",
    "run_deaminase_prep",
    "run_scatac_pseudobulk",
    "run_bedpe_pseudobulk",
    "run_downsample",
    "run_peaks_fimo",
    "analyze_footprints",
    "check_footprint_quality",
    "verify_benchmark_download",
    "run_benchmark_preprocess",
    "run_setup_environment",
    "run_autonomous_workflow",
    "build_peakseq_mapdir",
    "build_footprint_consensus",
    "bootstrap_scprinter_offline_cache",
    "ensure_hint_rgtdata",
    "ensure_scprinter_cache",
    "ensure_fimo",
    "ensure_cell_tf_list",
    "ensure_references",
    "ensure_pipeline_global_config",
    "fetch_benchmark_data",
    "find_unannotated_consensus",
    "benchmark_caller",
    "benchmark_naked",
    "benchmark_scbenchmark",
    "plot_benchmark",
    "plot_data",
    "plot_length_ridges",
    "plot_method_overview",
    "plot_accuracy_robustness_scalability",
    "plot_gwas_enrichment",
    "summarize_run",
    "make_browser_tracks",
    "sync_drivers",
    "sync_bundled_pipeline",
    "install_reference_bundle",
    "install_remote_apptainer",
    "stage_benchmark_fimo_cache",
    "stage_benchmark_reference_set",
    "stage_benchmark_chip_unions",
    "import_evaluate_reference_set_cache",
    "import_chip_union_beds",
    "confirm_evaluate_gt_staging",
    "pull_container_images",
    "job_health",
})

_NON_ANSWERS = frozenset({
    "?", "??", "idk", "i don't know", "i dont know", "don't know", "dont know",
    "not sure", "unsure", "no idea", "whatever", "n/a", "na", "none", "skip",
    "pass", "tbd", "todo", "unknown",
})

_PLACEHOLDERS = _NON_ANSWERS | frozenset({
    "changeme", "placeholder", "xxx", "null", "path", "/path/to/file",
    "<caller>", "<bam>", "<path>",
})

_PARAM_EQ = re.compile(
    r"\b(caller|assay|bam|peaks|genome|job_id|out_name|data_source|fragments|tf|"
    r"n_reads|n_fragments|n_barcodes)\s*[:=]\s*(\S+)",
    re.I,
)
_LIBRARY_EQ = re.compile(r"\b(n_reads|n_fragments|n_barcodes)\s*[:=]\s*(\S+)", re.I)
_PATH_TOKEN = re.compile(r"\S*/\S*")
_EXPLICIT_GENOME = re.compile(
    r"\b(?:use|using)\s+(?:the\s+)?(hg38|hg19|mm39|mm10)\b"
    r"|\b(?:reference\s+)?genome(?:\s+build)?\s+is\s+(hg38|hg19|mm39|mm10)\b"
    r"|\bon\s+(hg38|hg19|mm39|mm10)\b",
    re.I,
)
_QUOTED_GENOME_ASSIGN = re.compile(
    r"\bgenome\s*[:=]\s*([\"'“”‘’])(hg38|hg19|mm39|mm10|grch38|grch37|grcm39|grcm38)\1",
    re.I,
)
_QUOTED_SPAN = re.compile(
    r'"(?:[^"\\]|\\.)*"'
    r"|“[^”]*”"
    r"|(?<![\w])'(?:[^'\\]|\\.)*'(?![\w])",
)
_CLAUSE_SPLIT = re.compile(r"[;\n]|[.](?=\s|$)")
_POLARITY = re.compile(
    r"\b(?:do\s+not|don't|dont|cannot|can't|cant|never|avoid|without|not|no)\b"
    r"|\b(?:but|instead|rather)\b",
    re.I,
)
_POLARITY_RESET = frozenset({"but", "instead", "rather"})
_GENOME_ALIASES = {
    "hg38": "hg38",
    "grch38": "hg38",
    "hg19": "hg19",
    "grch37": "hg19",
    "mm39": "mm39",
    "grcm39": "mm39",
    "mm10": "mm10",
    "grcm38": "mm10",
}
# These operations select references, manifests, or jobs from a genome build
# even when the MCP schema leaves `genome` optional.
GENOME_DEPENDENT_TOOLS = frozenset({
    "plan_request",
    "assess_external_footprint",
    "check_external_evaluate_readiness",
    "plan_external_evaluate",
    "plan_tf_scope",
    "prepare_run",
    "ensure_hint_rgtdata",
    "ensure_fimo",
    "find_unannotated_consensus",
    "build_footprint_consensus",
    "plan_footprint_consensus_evaluate",
    "plan_peak_calling",
    "run_peak_calling",
    "make_browser_tracks",
    "check_run_readiness",
    "run_downstream",
    "run_ldsc",
    "run_finemapping",
    "run_gwas",
    "run_gchromvar",
    "benchmark_caller",
    "benchmark_naked",
    "benchmark_scbenchmark",
})
_TRUSTED_GENOME_SOURCES = frozenset({"answer"})
_STATED_GENOME_SOURCES = frozenset({"prompt", "answer"})
_TRUSTED_FACT_SOURCES = frozenset({"prompt", "answer", "tool"})
_SECRET_ARGUMENT = re.compile(
    r"password|passwd|token|secret|api_key|apikey|authorization|credential|private_key|access_key",
    re.I,
)
_TRUSTED_COUNT_SOURCES = frozenset({"prompt", "answer", "tool"})
_JOB_ID = re.compile(r"\bjob\s+#?(\d+)\b", re.I)
_IDENT = re.compile(r"[A-Za-z_][\w]*")
_GAP_PATTERNS = (
    re.compile(r"missing required (?:parameter|argument|field|input)s?\s*[: ]\s*[`'\"]?([A-Za-z_][\w]*)", re.I),
    re.compile(r"[`'\"]([A-Za-z_][\w]*)[`'\"] is required", re.I),
    re.compile(r"\b([A-Za-z_][\w]*) is required\b", re.I),
    re.compile(r"\brequires\s+[`'\"]?([A-Za-z_][\w]*)", re.I),
)
_INFRA = re.compile(
    r"\bssh\b|connection refused|timed out|timeout|traceback|"
    r"mcp tool call failed|sbatch failed|slurm error|disk quota|out of memory|"
    r"name or service not known|network is unreachable",
    re.I,
)
_FILE_OR_CONFIG = re.compile(
    r"no such file|not a directory|file not found|permission denied|"
    r"unsupported (analysis|configuration)|invalid configuration",
    re.I,
)

_LEADS = {
    "caller": "Which footprint caller should I use",
    "assay": "Which assay is this data",
    "bam": "What is the BAM path I should use",
    "peaks": "What is the peaks path I should use",
    "fragments": "What is the fragments file I should use",
    "genome": "Which genome build should I use",
    "job_id": "Which job ID should I check",
    "out_name": "What run name should I use",
    "data_source": "Where should I take the input data from",
    "tf": "Which transcription factor should I use",
    "motif_db": "Which motif database path should I use",
    "chip_bed": "Which ChIP BED path should I use",
}
_WHY = {
    "caller": "The run cannot be prepared until this is chosen.",
    "assay": "Shift and library settings depend on it.",
    "bam": "Alignments are read from this file.",
    "peaks": "This step needs those regions.",
    "fragments": "A single-cell run starts from this file.",
    "genome": "Reference files are selected from this build.",
    "job_id": "I need that id to look up the job.",
    "out_name": "Results are written under this name.",
    "data_source": "Setup either fetches a benchmark dataset or uses files you name.",
    "tf": "This step is limited to that factor.",
    "motif_db": "Motif search needs this database.",
    "chip_bed": "Evaluate needs this ChIP file.",
}


def _fact_record(
    task_id: str | None,
    parameter: str,
    value: Any,
    source: str,
    **extra: Any,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "parameter": parameter,
        "value": value,
        "source": source,
        "task_id": task_id,
    }
    for key, item in extra.items():
        if item is not None:
            row[key] = item
    return row


def canonical_user_genome(value: Any) -> str | None:
    """Normalize an explicit genome token. Anything else is not a selection."""
    token = str(value or "").strip().strip(".,;").lower().replace("_", "")
    return _GENOME_ALIASES.get(token)


def _positive_genome_text(text: str) -> str:
    """Keep positive clauses. Quoted examples and negated clauses are not selections."""
    protected = _QUOTED_GENOME_ASSIGN.sub(lambda match: f"genome={match.group(2)}", text or "")
    unquoted = _QUOTED_SPAN.sub(" ", protected)
    kept: list[str] = []
    for clause in _CLAUSE_SPLIT.split(unquoted):
        for piece in clause.split(","):
            polarity = True
            last = 0
            for match in _POLARITY.finditer(piece):
                if polarity:
                    kept.append(piece[last:match.start()])
                word = re.sub(r"\s+", " ", match.group(0).lower())
                polarity = word in _POLARITY_RESET
                last = match.end()
            if polarity:
                kept.append(piece[last:])
    return " ".join(kept)


def explicit_genome_values(text: str) -> list[str]:
    """Genome builds the user selected. Paths, quotes, and negated clauses are ignored."""
    found: list[str] = []

    def add(value: Any) -> None:
        build = canonical_user_genome(value)
        if build and build not in found:
            found.append(build)

    visible = _PATH_TOKEN.sub(" ", _positive_genome_text(text or ""))
    for match in _PARAM_EQ.finditer(visible):
        if match.group(1).lower() == "genome":
            add(match.group(2))
    for match in _EXPLICIT_GENOME.finditer(visible):
        add(next(group for group in match.groups() if group))
    return found


def conflict_resolution(answer: str, conflict: Mapping[str, Any]) -> str | None:
    """One conflicting build, explicitly selected. Anything else leaves the conflict."""
    allowed = [
        build for build in (
            canonical_user_genome(value) for value in (conflict.get("values") or [])
        )
        if build
    ]
    stated = explicit_genome_values(answer)
    if len(stated) > 1:
        return None
    bare = canonical_user_genome((answer or "").strip().strip(".,;"))
    chosen = bare or (stated[0] if len(stated) == 1 else None)
    if chosen and chosen in allowed:
        return chosen
    return None


def new_task(prompt: str) -> dict[str, Any]:
    task_id = uuid.uuid4().hex[:12]
    facts = extract_facts(prompt)
    stated = explicit_genome_values(prompt)
    conflict = None
    if len(stated) > 1:
        facts.pop("genome", None)
        conflict = {
            "values": stated,
            "reason": f"The request states {', '.join(stated)}.",
        }
    task = {
        "id": task_id,
        "original_prompt": prompt,
        "facts": facts,
        "sources": {key: "prompt" for key in facts},
        "fact_records": [
            _fact_record(task_id, key, value, "prompt")
            for key, value in facts.items()
        ],
        "answers": [],
        "pending": None,
        "completed": {},
        "executions": [],
        "unclassified_input": None,
        "messages": [],
        "status": "running",
        "question": None,
    }
    if conflict:
        task["genome_conflict"] = conflict
    return task


def remember_fact(task: dict[str, Any], parameter: str, value: Any, source: str, **extra: Any) -> None:
    """Store one parameter's value. The record stays on this task only."""
    task.setdefault("facts", {})[parameter] = value
    task.setdefault("sources", {})[parameter] = source
    task.setdefault("fact_records", []).append(
        _fact_record(task.get("id"), parameter, value, source, **extra)
    )


def extract_facts(text: str) -> dict[str, Any]:
    """Pull values the user actually stated. Do not infer a caller or a path."""
    facts: dict[str, Any] = {}
    for match in _PARAM_EQ.finditer(text or ""):
        key = match.group(1).lower()
        if key == "genome":
            continue
        facts[key] = match.group(2).strip(".,;")
    if "assay" not in facts:
        assay = assay_in(text or "")
        if assay:
            facts["assay"] = assay
    stated = explicit_genome_values(text or "")
    if len(stated) == 1:
        facts["genome"] = stated[0]
    if "job_id" not in facts:
        job = _JOB_ID.search(text or "")
        if job:
            facts["job_id"] = job.group(1)
    if "caller" not in facts:
        found = callers_mentioned(text or "")
        if len(found) == 1:
            facts["caller"] = canonical_caller_id(found[0])
            facts["caller_display"] = caller_display_name(found[0])
    for key, pattern in (
        ("bam", r"(\S+\.bam)\b"),
        ("peaks", r"(\S+\.(?:bed|narrowPeak))\b"),
        ("fragments", r"(\S+\.(?:tsv|bed)\.gz)\b"),
    ):
        if key not in facts:
            match = re.search(pattern, text or "")
            if match:
                facts[key] = match.group(1).strip(".,;")
    for key in COMPUTED_NOT_ASKED:
        if key not in facts:
            continue
        number = library_count(facts[key])
        if number is None:
            facts.pop(key, None)
        else:
            facts[key] = number
    return facts


def library_count(value: Any) -> int | float | None:
    """A numeric library size. Anything else is not a measurement."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        text = value.strip().rstrip(".,;")
        if re.fullmatch(r"\d+", text):
            return int(text)
        if re.fullmatch(r"\d+\.\d+", text):
            return float(text)
    return None


def library_assignments(text: str) -> dict[str, int | float]:
    """Explicit ``n_reads=``, ``n_fragments=``, or ``n_barcodes=`` values only."""
    found: dict[str, int | float] = {}
    for match in _LIBRARY_EQ.finditer(text or ""):
        number = library_count(match.group(2).strip(".,;"))
        if number is None:
            continue
        found[match.group(1).lower()] = number
    return found


def strip_library_assignments(text: str) -> str:
    """Remove numeric library assignments so they are not bound to another parameter."""
    def repl(match: re.Match[str]) -> str:
        if library_count(match.group(2).strip(".,;")) is None:
            return match.group(0)
        return " "

    return re.sub(r"\s+", " ", _LIBRARY_EQ.sub(repl, text or "")).strip()


def _remember_library_answers(task: dict[str, Any], text: str) -> None:
    """A later explicit assignment is an answer fact. A measurement is left as it is."""
    sources = task.get("sources") or {}
    for key, number in library_assignments(text).items():
        if sources.get(key) == "tool":
            continue
        remember_fact(task, key, number, "answer")


def assay_in(text: str) -> str | None:
    compact = re.sub(r"[\s_\-]", "", text).lower()
    if "scatac" in compact:
        return "scATAC"
    if "deaminase" in compact or "accessatac" in compact:
        return "deaminase"
    if "atac" in compact:
        return "ATAC"
    if "dnase" in compact:
        return "DNase"
    return None


def present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        text = value.strip()
        return bool(text) and text.lower() not in _PLACEHOLDERS
    if isinstance(value, (list, dict)):
        return bool(value)
    return True


def documented_default(_tool: str, _param: str, _facts: Mapping[str, Any], _prompt: str) -> Any:
    """No workflow value is filled in while the user has not stated it.

    An omitted genome is asked. A plan without BAM, peaks, or fragments asks
    where the data comes from instead of fetching the benchmark template.
    """
    return None


def _same_value(param: str, left: Any, right: Any) -> bool:
    """Compare one parameter's own values. Assay text may use the existing alias."""
    if isinstance(left, str) and isinstance(right, str):
        if left.strip() == right.strip():
            return True
        if param == "assay":
            named_left = assay_in(left)
            named_right = assay_in(right)
            return bool(named_left and named_right and named_left == named_right)
        return False
    return left == right


def resolve_arguments(
    tool: str,
    arguments: Mapping[str, Any] | None,
    schema: Mapping[str, Any] | None,
    facts: Mapping[str, Any],
    prompt: str,
    sources: Mapping[str, str] | None = None,
    genome_conflict: bool = False,
) -> tuple[dict[str, Any], list[str], dict[str, Any], dict[str, str]]:
    """Fill required holes from this parameter's fact or a documented default.

    Returns arguments, missing names, applied defaults, and the source of each
    required value that was kept. A model-supplied required value is dropped
    unless it matches this parameter's fact or a default. Library-size fields
    are still left for the tool to read.
    """
    schema = schema or {}
    sources = sources or {}
    required = [str(item) for item in (schema.get("required") or [])]
    properties = schema.get("properties") or {}
    filled = dict(arguments or {})
    missing: list[str] = []
    applied: dict[str, Any] = {}
    argument_sources: dict[str, str] = {}
    for param in required:
        if param in COMPUTED_NOT_ASKED:
            continue
        supplied = filled.get(param)
        fact = facts.get(param)
        prop = properties.get(param) if isinstance(properties.get(param), dict) else {}
        schema_default = prop.get("default") if isinstance(prop, dict) else None
        default = documented_default(tool, param, facts, prompt)
        if param == "genome" and _operation_needs_genome(tool, filled, facts):
            schema_default = None
            default = None
        if present(fact):
            filled[param] = fact
            argument_sources[param] = str(sources.get(param) or "prompt")
            continue
        if present(supplied) and present(schema_default) and _same_value(param, supplied, schema_default):
            argument_sources[param] = "default"
            continue
        if present(supplied) and present(default) and _same_value(param, supplied, default):
            argument_sources[param] = "default"
            continue
        if present(supplied):
            filled.pop(param, None)
            argument_sources[param] = "model"
            missing.append(param)
            continue
        if present(schema_default):
            filled[param] = schema_default
            applied[param] = schema_default
            argument_sources[param] = "default"
            continue
        if present(default):
            filled[param] = default
            applied[param] = default
            argument_sources[param] = "default"
            continue
        filled.pop(param, None)
        missing.append(param)
    _enforce_genome(
        tool, filled, facts, sources, missing, argument_sources, genome_conflict,
    )
    _enforce_footprint_qc(
        tool, filled, facts, sources, missing, argument_sources, genome_conflict,
    )
    _enforce_plan_data_source(tool, filled, facts, sources, missing, argument_sources)
    _apply_library_counts(filled, facts, sources, argument_sources)
    return filled, missing, applied, argument_sources


def _genome_argument(tool: str) -> str:
    """Parameter name that carries the build for this tool."""
    if tool == "ensure_hint_rgtdata":
        return "organism"
    return "genome"


def _operation_needs_genome(
    tool: str,
    filled: Mapping[str, Any],
    facts: Mapping[str, Any],
) -> bool:
    """True when this call selects a reference for a task-specific result."""
    if tool in GENOME_DEPENDENT_TOOLS:
        return True
    if tool == "plan_method_config":
        caller = str(filled.get("caller") or facts.get("caller") or "")
        return canonical_caller_id(caller) == "HINT"
    return False


def _enforce_genome(
    tool: str,
    filled: dict[str, Any],
    facts: Mapping[str, Any],
    sources: Mapping[str, str],
    missing: list[str],
    argument_sources: dict[str, str],
    genome_conflict: bool,
) -> None:
    """Optional schema genome is still required when the operation uses a build."""
    if not _operation_needs_genome(tool, filled, facts):
        return
    argument = _genome_argument(tool)
    source = str(sources.get("genome") or "")
    fact = facts.get("genome")
    trusted = present(fact) and source in _TRUSTED_GENOME_SOURCES and not genome_conflict
    extra = filled.get("extra")
    if isinstance(extra, dict):
        extra = dict(extra)
        extra.pop("genome", None)
        if trusted:
            extra["genome"] = fact
        filled["extra"] = extra
    if trusted:
        filled[argument] = fact
        if argument != "genome":
            filled.pop("genome", None)
        argument_sources["genome"] = source
        return
    filled.pop("genome", None)
    if argument != "genome":
        filled.pop(argument, None)
    argument_sources["genome"] = "model"
    if "genome" not in missing:
        missing.append("genome")


def _enforce_footprint_qc(
    tool: str,
    filled: dict[str, Any],
    facts: Mapping[str, Any],
    sources: Mapping[str, str],
    missing: list[str],
    argument_sources: dict[str, str],
    genome_conflict: bool,
) -> None:
    """Motif QC needs a selected reference. Cut-site profiling does not."""
    if tool != "analyze_footprints":
        return
    source = str(sources.get("genome") or "")
    fact = facts.get("genome")
    trusted = present(fact) and source in _TRUSTED_GENOME_SOURCES and not genome_conflict
    extra = filled.get("extra")
    if isinstance(extra, dict):
        extra = dict(extra)
        extra.pop("genome", None)
        if trusted:
            extra["genome"] = fact
        filled["extra"] = extra
    ref_source = str(sources.get("ref_fasta") or "")
    trusted_fasta = present(filled.get("ref_fasta")) and ref_source in _TRUSTED_FACT_SOURCES
    if trusted:
        filled["genome"] = fact
        argument_sources["genome"] = source
        return
    filled.pop("genome", None)
    if not trusted_fasta:
        filled.pop("ref_fasta", None)
    if present(filled.get("motif_db")) and not trusted_fasta:
        argument_sources["genome"] = "model"
        if "genome" not in missing:
            missing.append("genome")


def _enforce_plan_data_source(
    tool: str,
    filled: dict[str, Any],
    facts: Mapping[str, Any],
    sources: Mapping[str, str],
    missing: list[str],
    argument_sources: dict[str, str],
) -> None:
    """plan_request does not invent benchmark_template."""
    if tool != "plan_request":
        return
    source = str(sources.get("data_source") or "")
    fact = facts.get("data_source")
    if present(fact) and source in _TRUSTED_FACT_SOURCES:
        filled["data_source"] = fact
        argument_sources["data_source"] = source
        return
    for key in ("bam", "peaks", "fragments"):
        if present(facts.get(key)) and str(sources.get(key) or "") in _TRUSTED_FACT_SOURCES:
            filled["data_source"] = "user_paths"
            argument_sources["data_source"] = str(sources.get(key) or "prompt")
            return
    filled.pop("data_source", None)
    argument_sources["data_source"] = "model"
    if "data_source" not in missing:
        missing.append("data_source")


def _apply_library_counts(
    filled: dict[str, Any],
    facts: Mapping[str, Any],
    sources: Mapping[str, str],
    argument_sources: dict[str, str],
) -> None:
    """Keep a library count only when this task already trusts that parameter."""
    for param in COMPUTED_NOT_ASKED:
        source = str(sources.get(param) or "")
        number = library_count(facts.get(param))
        if number is not None and source in _TRUSTED_COUNT_SOURCES:
            filled[param] = number
            argument_sources[param] = source
        else:
            filled.pop(param, None)


def question_for(tool: str, param: str, *, follow_up: bool) -> str:
    lead = _LEADS.get(param, f"What should I use for {param}")
    if follow_up:
        return f"That still doesn't settle {param}. {lead}?"
    why = _WHY.get(param, f"This step needs {param} before {tool} can continue.")
    return f"{lead}? {why}"


def bind_answer(param: str, text: str, schema: Mapping[str, Any] | None) -> str | None:
    """Return the value to store, or None when the reply does not answer `param`."""
    raw = (text or "").strip()
    if not raw or raw.lower() in _NON_ANSWERS:
        return None
    props = (schema or {}).get("properties") or {}
    prop = props.get(param) if isinstance(props.get(param), dict) else {}
    enum = prop.get("enum") if isinstance(prop, dict) else None
    if enum:
        for item in enum:
            if raw.lower() == str(item).lower():
                return str(item)
        for item in enum:
            if re.search(rf"\b{re.escape(str(item))}\b", raw, re.I):
                return str(item)
        return None
    if param == "caller":
        found = callers_mentioned(raw)
        if len(found) == 1:
            return canonical_caller_id(found[0])
        if len(found) > 1:
            return None
        if re.fullmatch(r"\S+", raw):
            return raw
        return None
    if param == "assay":
        named = assay_in(raw)
        if named:
            return named
        if re.fullmatch(r"\S+", raw):
            return raw
        return None
    if param == "data_source":
        canon = _DATA_SOURCE_ALIASES.get(_trim_reply(raw).lower())
        if canon:
            return canon
        token = _trim_reply(raw)
        if re.fullmatch(r"\S+", token):
            return token
        return None
    if param == "cell_line":
        token = _trim_reply(raw)
        if token.upper() in {"K562", "GM12878"}:
            return "GM12878" if token.upper().startswith("GM") else "K562"
        return None
    if param == "genome":
        token = _trim_reply(raw)
        compact = re.sub(r"[\s=]", "", token).lower()
        bare = canonical_user_genome(token)
        if bare and compact == bare.lower():
            return bare
        found = explicit_genome_values(token)
        if len(found) == 1:
            build = found[0]
            allowed = {
                build.lower(),
                f"genome={build.lower()}",
                f"genome is {build.lower()}",
                f"genome{build.lower()}",
                f"genomeis{build.lower()}",
            }
            if token.lower() in allowed or compact in allowed:
                return build
        visible = _positive_genome_text(token)
        named: list[str] = []
        for match in re.finditer(
            r"\b(hg38|hg19|mm10|mm39|grch38|grch37|grcm39|grcm38)\b",
            visible,
            re.I,
        ):
            build = canonical_user_genome(match.group(1))
            if build and build not in named:
                named.append(build)
        if len(named) == 1:
            return named[0]
        return None
    if param == "job_id":
        match = re.search(r"\d+", raw)
        return match.group(0) if match else None
    if param in PATH_PARAMS or param.endswith("_path"):
        match = re.search(r"(\S+)", raw)
        token = match.group(1).strip(".,;") if match else ""
        if "/" not in token and not token.startswith("."):
            return None
        return token
    if "\n" in raw or len(raw) > 300:
        return None
    return raw


def apply_answer(task: dict[str, Any], answer: str, schemas: Mapping[str, Mapping[str, Any]]) -> str:
    """Bind `answer` to the open question.

    Returns ``ready`` (call the paused tool), ``follow_up``, or ``next``.
    """
    pending = task.get("pending") or {}
    tool = pending.get("tool")
    asked = pending.get("asked")
    if not tool or not asked:
        task["status"] = "running"
        return "ready"
    schema = schemas.get(tool) or {}
    _remember_library_answers(task, answer)
    bound = bind_answer(asked, strip_library_assignments(answer), schema)
    conflict = task.get("genome_conflict") if asked == "genome" else None
    if isinstance(conflict, dict):
        chosen = conflict_resolution(answer, conflict)
        bound = chosen
    elif asked == "genome" and bound is None and confirms_genome_candidate(answer):
        source = str((task.get("sources") or {}).get("genome") or "")
        candidate = (task.get("facts") or {}).get("genome")
        if candidate and source in {"prompt", "tool"}:
            bound = str(candidate)
    task.setdefault("answers", []).append({
        "parameter": asked,
        "text": answer,
        "accepted": bound is not None,
    })
    if bound is None:
        pending["follow_up"] = True
        task["pending"] = pending
        if asked == "genome":
            row = genome_q_row(task, status="pending")
            _store_genome_question(task, row)
            task["question"] = render_genome_q(row)
        else:
            task["question"] = question_for(tool, asked, follow_up=True)
        task["status"] = "awaiting_user"
        return "follow_up"
    before = (task.get("facts") or {}).get(asked)
    before_source = (task.get("sources") or {}).get(asked)
    if asked == "genome":
        task.pop("genome_conflict", None)
    remember_fact(task, asked, bound, "answer")
    if asked == "caller":
        task.setdefault("facts", {})["caller_display"] = caller_display_name(bound)
    task.setdefault("confirmations", []).append({
        "parameter": asked,
        "before": before,
        "after": bound,
        "source_before": before_source,
        "source_after": "answer",
        "status": "confirmed",
        "text": answer,
    })
    if asked == "genome":
        row = genome_q_row(task, status="confirmed")
        row["user_choice"] = bound
        _store_genome_question(task, row)
    task["last_answer"] = bound
    filled, missing, applied, arg_sources = resolve_arguments(
        tool,
        pending.get("arguments") or {},
        schema,
        task["facts"],
        task.get("original_prompt") or "",
        task.get("sources") or {},
        genome_conflict=bool(task.get("genome_conflict")),
    )
    pending["arguments"] = filled
    pending["missing"] = missing
    pending["applied_defaults"] = applied
    pending["argument_sources"] = arg_sources
    pending["follow_up"] = False
    task["pending"] = pending
    if missing:
        pending["asked"] = missing[0]
        if missing[0] == "genome":
            row = genome_q_row(task, status="pending")
            _store_genome_question(task, row)
            task["question"] = render_genome_q(row)
        else:
            task["question"] = question_for(tool, missing[0], follow_up=False)
        task["status"] = "awaiting_user"
        return "next"
    task["status"] = "running"
    return "ready"


_GENOME_CONFIRM = {
    "yes", "ok", "confirm", "use this", "use the inference", "this one",
}
_GENOME_CHOICES = ("hg38", "hg19", "mm10", "mm39")


def confirms_genome_candidate(text: str) -> bool:
    compact = re.sub(r"[\s.!]", "", (text or "").strip().lower())
    return compact in _GENOME_CONFIRM


def genome_q_row(task: Mapping[str, Any], *, status: str = "pending") -> dict[str, Any]:
    """One genome question. A candidate is not a confirmed configuration."""
    facts = task.get("facts") or {}
    sources = task.get("sources") or {}
    conflict = task.get("genome_conflict") if isinstance(task.get("genome_conflict"), dict) else None
    source = str(sources.get("genome") or "")
    named = str(facts.get("genome") or "") if source in {"prompt", "tool", "answer"} else ""
    if conflict:
        values = [str(item) for item in (conflict.get("values") or []) if item]
        return {
            "id": "genome",
            "question": "Which reference genome should this analysis use?",
            "candidates": values,
            "choices": list(dict.fromkeys([*values, *_GENOME_CHOICES])),
            "inferred": None,
            "stated": None,
            "evidence": str(conflict.get("reason") or "Input files name different genomes."),
            "confidence": "conflict",
            "conflict": True,
            "status": "pending" if status != "confirmed" else "confirmed",
            "user_choice": named if status == "confirmed" else None,
        }
    if source == "tool" and named:
        evidence = "Reference sequence information in the input files matches this genome."
        confidence = "inferred"
        inferred, stated = named, None
    elif source in {"prompt", "answer"} and named:
        evidence = "The user wrote this genome. It is not the final configuration until it is confirmed."
        confidence = "stated"
        inferred, stated = None, named
    else:
        evidence = "No reference file can be judged. The genome in the site configuration was not adopted."
        confidence = "unknown"
        inferred, stated = None, None
        named = ""
    return {
        "id": "genome",
        "question": "Which reference genome should this analysis use?",
        "candidates": [named] if named else [],
        "choices": list(_GENOME_CHOICES),
        "inferred": inferred,
        "stated": stated,
        "evidence": evidence,
        "confidence": confidence,
        "conflict": False,
        "status": status,
        "user_choice": named if status == "confirmed" else None,
    }


def render_genome_q(row: Mapping[str, Any]) -> str:
    lines = ["Q: Which reference genome should this analysis use?"]
    if row.get("conflict"):
        lines.append("Evidence from multiple files conflicts.")
    elif row.get("inferred"):
        lines.append(f"Inferred candidate: {row['inferred']}")
    elif row.get("stated"):
        lines.append(f"Candidate you named: {row['stated']}")
    else:
        lines.append("No reliable candidate. Nothing is pre-selected.")
    lines.append(f"Evidence: {row.get('evidence')}")
    lines.append(f"Confidence: {row.get('confidence')}")
    lines.append("Please confirm:")
    for item in row.get("choices") or _GENOME_CHOICES:
        lines.append(f"- {item}")
    lines.append("- Other (name it)")
    return "\n".join(lines)


def _store_genome_question(task: dict[str, Any], row: dict[str, Any]) -> None:
    rows = [item for item in (task.get("q_table") or []) if not (isinstance(item, dict) and item.get("id") == "genome")]
    rows.append(row)
    task["q_table"] = rows


def open_question(
    task: dict[str, Any],
    tool: str,
    arguments: Mapping[str, Any],
    missing: list[str],
    *,
    follow_up: bool = False,
) -> None:
    asked = missing[0]
    task["pending"] = {
        "tool": tool,
        "arguments": dict(arguments),
        "missing": list(missing),
        "asked": asked,
        "follow_up": follow_up,
        "already_executed": False,
    }
    if asked == "genome":
        row = genome_q_row(task, status="pending")
        _store_genome_question(task, row)
        task["question"] = render_genome_q(row)
    else:
        task["question"] = question_for(tool, asked, follow_up=follow_up)
    task["status"] = "awaiting_user"


def harvest_facts(
    result: Mapping[str, Any],
    facts: dict[str, Any],
    sources: dict[str, str],
    records: list[dict[str, Any]] | None = None,
    *,
    task_id: str | None = None,
    tool: str | None = None,
    tool_call_id: str | None = None,
    cache_id: str | None = None,
) -> dict[str, Any]:
    """Copy result fields onto the same parameter name. Never onto a different one."""
    if result.get("ok") is False:
        return {}
    conflict = _harvest_genome(result, facts, sources, records, task_id, tool, tool_call_id, cache_id)
    for key in HARVEST_KEYS:
        if key == "genome":
            continue
        if key in facts and present(facts.get(key)):
            continue
        value = result.get(key)
        if isinstance(value, str):
            value = value.strip()
        if not present(value) or isinstance(value, (list, dict)):
            continue
        facts[key] = value
        sources.setdefault(key, "tool")
        if records is not None:
            records.append(_fact_record(
                task_id,
                key,
                value,
                "tool",
                tool=tool,
                tool_call_id=tool_call_id,
                cache_key=cache_id,
            ))
    for key, number in measured_library_counts(result).items():
        if present(facts.get(key)) and sources.get(key) in {"prompt", "answer", "tool"}:
            continue
        facts[key] = number
        sources[key] = "tool"
        if records is not None:
            records.append(_fact_record(
                task_id,
                key,
                number,
                "tool",
                tool=tool,
                tool_call_id=tool_call_id,
                cache_key=cache_id,
            ))
    if conflict:
        return {"genome_conflict": conflict}
    return {}


def _harvest_genome(
    result: Mapping[str, Any],
    facts: dict[str, Any],
    sources: dict[str, str],
    records: list[dict[str, Any]] | None,
    task_id: str | None,
    tool: str | None,
    tool_call_id: str | None,
    cache_id: str | None,
) -> dict[str, Any] | None:
    """Use assembly measured on the input. A configured reference FASTA is not evidence."""
    measured: list[str] = []

    def add(value: Any) -> None:
        build = canonical_user_genome(value) if isinstance(value, str) else None
        if build and build not in measured:
            measured.append(build)

    add(result.get("genome"))
    for section in ("alignment", "peaks", "fragments"):
        block = result.get(section)
        if isinstance(block, dict):
            add(block.get("assembly"))
    if len(measured) > 1:
        return {
            "values": measured,
            "reason": f"Inspection measured {', '.join(measured)}.",
        }
    if len(measured) != 1:
        return None
    build = measured[0]
    current = facts.get("genome")
    current_source = str(sources.get("genome") or "")
    if present(current) and current_source in _STATED_GENOME_SOURCES and str(current) != build:
        return {
            "values": [str(current), build],
            "reason": f"You selected {current}, and inspection measured {build}.",
        }
    if present(current) and current_source in _STATED_GENOME_SOURCES:
        return None
    facts["genome"] = build
    sources["genome"] = "tool"
    if records is not None:
        records.append(_fact_record(
            task_id, "genome", build, "tool",
            tool=tool, tool_call_id=tool_call_id, cache_key=cache_id,
        ))
    return None


def classify_result(result: Any) -> tuple[str, list[str]]:
    """Classify a result that has already come back from a tool.

    A returned payload is not clarification. ``missing_required``,
    ``needs_clarification``, and error text such as "is required" do not prove
    that the tool avoided execution and side effects.
    """
    if not isinstance(result, dict):
        return "technical", []
    if result.get("blocked") or result.get("technical") is True or result.get("ok") is False:
        return "technical", []
    return "ok", []


def _named_gaps(result: Mapping[str, Any]) -> list[str]:
    found: list[str] = []

    def add(value: Any) -> None:
        if not isinstance(value, str):
            value = str(value) if value is not None else ""
        name = value.strip()
        if not _IDENT.fullmatch(name):
            return
        if name in COMPUTED_NOT_ASKED or name in found:
            return
        found.append(name)

    raw = result.get("missing_required")
    if isinstance(raw, str):
        add(raw)
    elif isinstance(raw, list):
        for item in raw:
            add(item)
    if result.get("needs_clarification") is True:
        add(result.get("parameter"))
    for pattern in _GAP_PATTERNS:
        match = pattern.search(str(result.get("error") or ""))
        if match:
            add(match.group(1))
            break
    return found


_LIGHT_PREFIX = re.compile(
    r"^(?:please\s+)?(?:use|using|try|with|it(?:'s| is)|the\s+\w+\s+is)\s+",
    re.I,
)
_TASK_INTENT = re.compile(
    r"\b(?:start(?:\s+over)?|new\s+task|switch|instead|forget|check|submit|prepare|plan|"
    r"inspect|download|fetch|analyze|evaluate|resume|run)\b",
    re.I,
)
_DISPOSITION_CONTINUE = re.compile(
    r"(?:continue|continue the (?:original|previous|same) task|same task|"
    r"keep the original|answer|answer the question|use it as the answer)",
    re.I,
)
_DISPOSITION_NEW = re.compile(
    r"(?:new task|start a new task|start new task|start over|begin a new task|begin new task)",
    re.I,
)


def replay_authorization(name: str) -> str:
    """The only reply that may run this pending tool again."""
    verb = "submit" if name == "submit_job" or name.startswith("submit_") else "run"
    return f"{verb} {name} again"


_REPLAY_NO = re.compile(r"(?:no|leave it|leave the existing job|keep the existing result)", re.I)
_RESUME_RECENT = re.compile(r"(?:resume|continue|restore)(?: the)? suspended(?: task)?", re.I)
_RESUME_ID = re.compile(r"(?:resume|continue|restore) task\s+(\S+)", re.I)


def measured_library_counts(result: Mapping[str, Any]) -> dict[str, int | float]:
    """Counts a tool measured. A declared ``given`` value is not a measurement."""
    if result.get("ok") is False:
        return {}
    found: dict[str, int | float] = {}
    source = str(result.get("count_source") or "").strip().lower()
    if source and source != "given":
        for key in COMPUTED_NOT_ASKED:
            number = library_count(result.get(key))
            if number is not None:
                found[key] = number
    alignment = result.get("alignment")
    if isinstance(alignment, dict):
        mapped = library_count(alignment.get("mapped_reads"))
        if mapped is not None and "n_reads" not in found:
            found["n_reads"] = mapped
        for key in ("n_fragments", "n_barcodes"):
            number = library_count(alignment.get(key))
            if number is not None and key not in found:
                found[key] = number
    return found


def is_effectful(name: str, arguments: Mapping[str, Any] | None = None) -> bool:
    if name == "confirmation_policy" and arguments:
        if arguments.get("waive") or arguments.get("restore") is not None:
            return True
    if name == "check_reference_paths" and arguments and arguments.get("confirm_repair"):
        return True
    return name in _EFFECTFUL_TOOLS


def note_execution(
    task: dict[str, Any],
    name: str,
    arguments: Mapping[str, Any],
    result: Any,
    tool_call_id: str,
) -> dict[str, Any] | None:
    """Remember a side-effecting call that already reached the tool."""
    if not is_effectful(name, arguments):
        return None
    complete = False
    if isinstance(result, dict) and result.get("ok") is not False:
        kind, _gaps = classify_result(result)
        complete = kind == "ok"
        if name == "submit_job" and not (result.get("job_id") or result.get("slurm_job_id")):
            complete = False
    record = {
        "tool": name,
        "arguments": dict(arguments),
        "result": result,
        "already_executed": True,
        "complete": complete,
        "tool_call_id": tool_call_id,
    }
    task.setdefault("executions", []).append(record)
    return record


def latest_execution(task: Mapping[str, Any], name: str) -> dict[str, Any] | None:
    found = None
    for row in task.get("executions") or []:
        if isinstance(row, dict) and row.get("tool") == name and row.get("already_executed"):
            found = row
    return found


def _same_arguments(left: Any, right: Any) -> bool:
    return json.dumps(left or {}, sort_keys=True, default=str) == json.dumps(right or {}, sort_keys=True, default=str)


def replay_blocked(
    task: Mapping[str, Any],
    name: str,
    arguments: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """An effectful tool that already ran cannot be called again on the model's say-so.

    A confirmation covers this task, this tool, and the arguments saved on the
    pending question. Different arguments need their own confirmation.
    """
    requested = arguments if arguments is not None else ((task.get("pending") or {}).get("arguments") or {})
    if not is_effectful(name, requested if isinstance(requested, Mapping) else None):
        return None
    record = latest_execution(task, name)
    if record is None:
        return None
    pending = task.get("pending") or {}
    if (
        pending.get("replay_confirmed")
        and pending.get("tool") == name
        and _same_arguments(pending.get("arguments"), requested)
    ):
        return None
    return record


def argument_summary(arguments: Mapping[str, Any] | None, *, limit: int = 240) -> str:
    """Scalar arguments from the saved call. Secret parameters are not shown."""
    if not isinstance(arguments, Mapping) or not arguments:
        return ""
    parts: list[str] = []
    for key in sorted(arguments):
        value = arguments[key]
        if isinstance(value, (dict, list)) or value is None:
            continue
        if _SECRET_ARGUMENT.search(str(key)):
            shown = "<redacted>"
        else:
            shown = str(value).replace("?", "").replace("\n", " ")
        parts.append(f"{key}={shown}")
    del limit
    return ", ".join(parts)


def replay_question(
    name: str,
    record: Mapping[str, Any],
    arguments: Mapping[str, Any] | None = None,
) -> str:
    phrase = replay_authorization(name)
    result = record.get("result") if isinstance(record.get("result"), dict) else {}
    job = result.get("job_id") or result.get("slurm_job_id")
    if name == "submit_job":
        if job and record.get("complete"):
            lead = f"submit_job already ran as job {job}."
        else:
            lead = "submit_job already ran and its result is incomplete."
    elif not record.get("complete", False):
        lead = f"{name} already ran and its result is incomplete."
    else:
        lead = f"{name} already ran."
    summary = argument_summary(arguments)
    detail = f" Next call: {summary}." if summary else ""
    return f"{lead}{detail} It will not run again unless you reply {phrase}?"


def open_replay_question(
    task: dict[str, Any],
    name: str,
    arguments: Mapping[str, Any],
    record: Mapping[str, Any],
) -> None:
    task["pending"] = {
        "tool": name,
        "arguments": dict(arguments),
        "missing": [],
        "asked": None,
        "already_executed": True,
        "awaiting_replay": True,
        "execution": dict(record),
    }
    task["question"] = replay_question(name, record, arguments)
    task["status"] = "awaiting_user"


def suspended_selector(text: str) -> str | None:
    """Return ``''`` for the latest suspended task, an id, or None when this is not a resume."""
    raw = (text or "").strip()
    if _RESUME_RECENT.fullmatch(raw):
        return ""
    match = _RESUME_ID.fullmatch(raw)
    if match:
        return match.group(1)
    return None


_REPLY_PUNCT = " .。．!！?？"
_ASSAY_ONLY = {
    "atac", "atacseq", "dnase", "dnaseseq", "scatac", "scatacseq",
    "deaminase", "deaminaseseq", "access", "accessatac", "pseudocutsite",
}
_DATA_SOURCE_ALIASES = {
    "benchmark template": "benchmark_template",
    "benchmark_template": "benchmark_template",
    "the benchmark template": "benchmark_template",
    "user paths": "user_paths",
    "user_paths": "user_paths",
    "my files": "user_paths",
}
_GENOME_ONLY = {"hg38", "hg19", "mm10", "mm39"}


def _trim_reply(raw: str) -> str:
    return _LIGHT_PREFIX.sub("", raw).strip(_REPLY_PUNCT)


def _is_pure_parameter_reply(param: str, raw: str, bound: str) -> bool:
    """A reply that only supplies this parameter. Task wording is not one."""
    if _TASK_INTENT.search(raw):
        return False
    trimmed = _trim_reply(raw)
    if param == "job_id":
        return bool(re.fullmatch(r"(?:job\s*#?)?\d+", trimmed, re.I))
    if param == "assay":
        named = assay_in(trimmed)
        compact = re.sub(r"[\s_\-]", "", trimmed).lower()
        return bool(named) and named == assay_in(bound) and compact in _ASSAY_ONLY
    if param == "data_source":
        canon = _DATA_SOURCE_ALIASES.get(trimmed.lower())
        return canon is not None and canon == bound
    if param == "cell_line":
        return trimmed.upper() in {"K562", "GM12878"} and trimmed.upper() == bound.upper()
    if param == "genome":
        compact = re.sub(r"[\s=]", "", trimmed).lower()
        allowed = {bound.lower(), f"genome{bound.lower()}", f"genomeis{bound.lower()}"}
        if compact not in allowed:
            return False
        bare = canonical_user_genome(trimmed)
        if bare and bare.lower() == bound.lower():
            return True
        found = explicit_genome_values(trimmed)
        return len(found) == 1 and found[0].lower() == bound.lower()
    if trimmed != bound and trimmed.lower() != bound.lower():
        return False
    return " " not in trimmed


def classify_input(param: str | None, text: str, schema: Mapping[str, Any] | None) -> str:
    """``answer``, ``non_answer``, ``new_task``, or ``ambiguous``. Length is not the rule."""
    raw = strip_library_assignments(text)
    if not raw or raw.lower() in _NON_ANSWERS:
        return "non_answer"
    if not param:
        return "new_task" if _TASK_INTENT.search(raw) else "non_answer"
    bound = bind_answer(param, raw, schema)
    if bound is not None and _is_pure_parameter_reply(param, raw, str(bound)):
        return "answer"
    if bound is not None:
        return "ambiguous"
    if _TASK_INTENT.search(raw):
        return "new_task"
    return "non_answer"


def _ask_disposition(task: dict[str, Any], text: str, kind: str) -> dict[str, Any]:
    pending = task.setdefault("pending", {}) or {}
    pending["awaiting_disposition"] = kind
    task["pending"] = pending
    task["unclassified_input"] = text
    param = pending.get("asked") or "that value"
    if kind == "new_task":
        task["question"] = (
            f"That looks like a new task. Should I start it as a new task, "
            f"or continue answering the previous question about {param}?"
        )
    else:
        task["question"] = (
            f"That could answer {param} or change the task. "
            f"Should I use it as the answer, or start a new task?"
        )
    task["status"] = "awaiting_user"
    return {"action": "ask"}


def _disposition_choice(text: str) -> str:
    raw = (text or "").strip()
    if _DISPOSITION_CONTINUE.fullmatch(raw):
        return "continue"
    if _DISPOSITION_NEW.fullmatch(raw):
        return "new"
    return "unclear"


def _replay_choice(text: str, tool: str | None) -> str:
    raw = (text or "").strip()
    if tool and raw.lower() == replay_authorization(tool).lower():
        return "yes"
    if _REPLAY_NO.fullmatch(raw):
        return "no"
    return "unclear"


def classify_user_turn(
    task: dict[str, Any],
    text: str,
    schemas: Mapping[str, Mapping[str, Any]],
    *,
    has_suspended: bool,
) -> dict[str, Any]:
    """Decide whether this prompt answers the open task, or must be asked about first."""
    selector = suspended_selector(text)
    if has_suspended and selector is not None:
        return {"action": "resume_suspended", "selector": selector}
    pending = task.get("pending") or {}
    if pending.get("awaiting_replay"):
        choice = _replay_choice(text, str(pending.get("tool") or ""))
        if choice == "yes":
            pending["replay_confirmed"] = True
            pending["awaiting_replay"] = False
            task["pending"] = pending
            return {"action": "replay_yes"}
        if choice == "no":
            return {"action": "replay_no"}
        task["status"] = "awaiting_user"
        return {"action": "ask"}
    if pending.get("awaiting_disposition"):
        choice = _disposition_choice(text)
        if choice == "unclear":
            task["status"] = "awaiting_user"
            return {"action": "ask"}
        stored = task.get("unclassified_input")
        kind = pending.pop("awaiting_disposition", None)
        task["unclassified_input"] = None
        task["pending"] = pending
        if choice == "new" and stored:
            return {"action": "start_new", "text": stored}
        if choice == "continue" and kind == "ambiguous" and stored:
            return {"action": "apply", "text": stored}
        tool = pending.get("tool")
        asked = pending.get("asked")
        if tool and asked:
            task["question"] = question_for(tool, asked, follow_up=False)
        task["status"] = "awaiting_user"
        return {"action": "reask"}
    schema = schemas.get(str(pending.get("tool") or "")) or {}
    kind = classify_input(pending.get("asked"), text, schema)
    if kind in {"new_task", "ambiguous"}:
        return _ask_disposition(task, text, kind)
    return {"action": "apply", "text": text}


def trusted_replay_arguments(call: Mapping[str, Any]) -> dict[str, Any]:
    """Drop library counts the trace does not attribute to the user or a tool."""
    arguments = dict(call.get("arguments") or {})
    sources = call.get("argument_sources") if isinstance(call.get("argument_sources"), Mapping) else {}
    for key in COMPUTED_NOT_ASKED:
        if str(sources.get(key) or "") not in _TRUSTED_COUNT_SOURCES:
            arguments.pop(key, None)
    return arguments


def plan_replay_call(
    call: Mapping[str, Any],
    *,
    allow_submit: bool,
    submission_blocked: Callable[..., str | None],
) -> dict[str, Any]:
    """Decide one replay step. The submit switch does not hold an effectful call."""
    name = str(call.get("name") or "")
    arguments = trusted_replay_arguments(call)
    blocked = submission_blocked(name, arguments, allow_submit=allow_submit)
    if blocked:
        return {"name": name, "arguments": arguments, "send": False, "blocked": True, "ok": False}
    return {"name": name, "arguments": arguments, "send": True, "blocked": False, "ok": True}


async def run_replay_calls(
    calls: list[Any],
    *,
    allow_submit: bool,
    call_tool: Callable[..., Awaitable[Any]],
    submission_blocked: Callable[..., str | None],
) -> list[dict[str, Any]]:
    """Re-issue trace calls without an LLM.

    Untrusted library counts are not sent. An effectful tool is sent. The
    retired submit switch does not hold it back.
    """
    out: list[dict[str, Any]] = []
    for call in calls:
        plan = plan_replay_call(
            call,
            allow_submit=allow_submit,
            submission_blocked=submission_blocked,
        )
        if not plan["send"]:
            out.append({
                "name": plan["name"],
                "blocked": plan["blocked"],
                "ok": plan["ok"],
                "sent": False,
            })
            continue
        result = await call_tool(plan["name"], plan["arguments"])
        ok = isinstance(result, dict) and result.get("ok", True) is not False
        out.append({"name": plan["name"], "blocked": False, "ok": ok, "sent": True})
    return out


def cache_key(name: str, arguments: Mapping[str, Any]) -> str:
    return json.dumps({"name": name, "arguments": arguments}, sort_keys=True, default=str)


_LIVE_JOB_STATES = {
    "PENDING",
    "RUNNING",
    "CONFIGURING",
    "COMPLETING",
    "SUSPENDED",
    "STOPPED",
    "REQUEUED",
    "RESIZING",
    "SIGNALING",
    "STAGE_OUT",
    "PREEMPTED",
}
_MONITOR_SHAPE_KEYS = ("queue", "accounting", "state", "scheduler", "last_known_status")


def _job_state_token(value: Any) -> str:
    text = str(value or "").strip().upper()
    if not text:
        return ""
    return text.split()[0]


def _job_states(result: Mapping[str, Any]) -> list[str]:
    states: list[str] = []
    direct = _job_state_token(result.get("state"))
    if direct:
        states.append(direct)
    for key in ("queue", "accounting"):
        rows = result.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            token = _job_state_token(row.get("state"))
            if token:
                states.append(token)
    last = _job_state_token(result.get("last_known_status"))
    if last:
        states.append(last)
    return states


def cache_result_reusable(name: str, result: Mapping[str, Any]) -> bool:
    """Whether a tool result may be replayed as an available cache hit.

    A read-only success can be reused. ``monitor_remote_slurm_job`` is reused
    only after the scheduler reports a settled ``COMPLETED`` job. A queued or
    running job stays live and is monitored again. A failure, cancellation, or
    an incomplete result is not presented as an available cache hit. A result
    that is only an echo, with no scheduler fields, stays reusable.
    """
    if result.get("ok") is False or result.get("error"):
        return False
    if name != "monitor_remote_slurm_job":
        return True
    if not any(key in result for key in _MONITOR_SHAPE_KEYS):
        return True
    states = _job_states(result)
    if not states:
        return False
    if any(state in _LIVE_JOB_STATES or state.startswith("CANCEL") for state in states):
        return False
    if any(state != "COMPLETED" for state in states):
        return False
    queue = result.get("queue")
    if isinstance(queue, list) and queue:
        return False
    return True
