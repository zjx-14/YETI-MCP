"""Fixed-choice questions: options, what each option means, and how to judge it.

The stored text is English. Nothing here pre-selects an answer.
"""

from __future__ import annotations

from typing import Any

from .motif_strategy import prompt_motif_strategy

_PRESENT = (
    "Show question_en and every option's label_en, explanation_zh, and judgment_zh. "
    "The text is English. Do not omit the judgment and do not pre-select an option."
)


def _card(
    *,
    slot: str,
    q_table_field: str,
    question: str,
    judgment: str,
    options: list[dict[str, str]],
    must_ask: bool = True,
) -> dict[str, Any]:
    return {
        "ok": True,
        "slot": slot,
        "q_table_field": q_table_field,
        "question_zh": question,
        "question_en": question,
        "must_ask": must_ask,
        "default_if_unclear": None,
        "present": _PRESENT,
        "judgment_zh": judgment,
        "options": options,
        "allowed_values": [item["id"] for item in options],
    }


def _opt(
    option_id: str,
    label: str,
    explanation: str,
    judgment: str,
) -> dict[str, str]:
    return {
        "id": option_id,
        "label_zh": label,
        "label_en": label,
        "explanation_zh": explanation,
        "judgment_zh": judgment,
    }



_CARDS: dict[str, dict[str, Any]] = {
    "Q1": _card(
        slot="Q1",
        q_table_field="goal",
        question="How far should this analysis go?",
        judgment=(
            "Choose by the result to deliver, not by guessing from the file type. "
            "All three GWAS options require scATAC-seq with cell-type labels. One library-wide pseudo-bulk is not enough. "
            "After evaluate is chosen, Q10 still has to confirm it. The default is not to evaluate. "
            "There is no default goal."
        ),
        options=[
            _opt(
                "footprint_only",
                "Footprint BED only",
                "Call footprints and return the intervals. No motif annotation and no AUPRC.",
                "Choose this when the intervals themselves are enough and annotation or enrichment will be done separately. Bulk and scATAC-seq both qualify.",
            ),
            _opt(
                "footprint_motif",
                "Footprint plus motif annotation",
                "Label intervals with a motif or TF in addition to the footprint BED.",
                "Choose this to know which TF motifs the intervals overlap, without an AUPRC comparison to ChIP.",
            ),
            _opt(
                "footprint_evaluate",
                "Also evaluate AUPRC against ChIP",
                "After footprints and motifs, compute AUPRC against TF ChIP. The profile is fixed to main.",
                "Choose this to compare accuracy with the benchmark. The cell line is then confirmed as K562, GM12878, or another line. Another line must supply its own ChIP. The K562 or GM12878 default ChIP is not used.",
            ),
            _opt(
                "gwas_ldsc",
                "GWAS LDSC cell-type heritability",
                "Run LDSC on per-cell-type footprints to estimate each cell type's contribution to trait heritability. The profile is fixed to scbenchmark.",
                "Choose this for heritability enrichment when scATAC-seq has cell-type labels. Do not choose it without those labels.",
            ),
            _opt(
                "gwas_gchromvar",
                "GWAS g-chromVAR",
                "Run g-chromVAR on per-cell-type footprints. The profile is fixed to scbenchmark.",
                "This also requires per-cell-type scATAC-seq. Choose it when the method is g-chromVAR rather than LDSC.",
            ),
            _opt(
                "gwas_full",
                "GWAS LDSC and g-chromVAR",
                "Run both GWAS annotations. The profile is fixed to scbenchmark.",
                "Choose this when both enrichments are required. The data requirement is the same as LDSC alone: cell types are required, not one library-wide bulk.",
            ),
        ],
    ),
    "Q2": _card(
        slot="Q2",
        q_table_field="assay",
        question="Which assay is this?",
        judgment=(
            "Choose by the experimental protocol. Do not infer the assay from hg38, a cell line, or an accession in a path. "
            "If a later inspect_inputs fragment-length check disagrees with the chosen assay, tell the user and change it. Do not relabel quietly. "
            "There is no default assay."
        ),
        options=[
            _opt(
                "DNase",
                "Bulk DNase-seq",
                "Requires a BAM and peaks. Cut sites are DNase cuts. There is no Tn5 shift.",
                "Choose this when the experiment is DNase and the data are a bulk BAM. ACCESS-ATAC can also run on that BAM.",
            ),
            _opt(
                "ATAC",
                "Bulk ATAC-seq",
                "Requires a BAM and peaks. Each method applies its own +4/-5 Tn5 shift. Do not shift a BAM that is already shifted.",
                "Choose this for bulk ATAC. Do not label scATAC-seq fragments as ATAC.",
            ),
            _opt(
                "scATAC",
                "scATAC-seq",
                "Requires fragments, plus barcodes, an h5ad, or a barcode-to-cell-type table. Pseudo-bulk comes before calling.",
                "Choose this when the data are single-cell fragments. A missing barcode whitelist is not a silent merge of every cell. The aggregation has to be asked. GWAS must aggregate by cell type.",
            ),
            _opt(
                "deaminase",
                "deaminase-based assay",
                "One assay. Cut-site methods expand pseudo-cuts first. ACCESS-ATAC reads the original BAM and does not expand it.",
                "Choose this for a deaminase-based assay. Cut-site callers, including Footprint-tools, use the expanded pseudo-cutsite BAM. ACCESS-ATAC reads the original BAM. Do not skip ACCESS-ATAC because the expanded sample has no ACCESS-ATAC result.",
            ),
        ],
    ),
    "Q3": _card(
        slot="Q3",
        q_table_field="motif_mode",
        question="Which motif-annotation scope do you need?",
        judgment=(
            "This is the annotation scope. It is not the method category used at calling time, and it is not which AUPRC evaluate uses. "
            "Do not ask this when the request is footprints only, with no annotation. "
            "There is no default scope."
        ),
        options=[
            _opt(
                "annotated",
                "Per-TF annotated motifs",
                "Label each footprint with a known TF motif so later results can be read by TF.",
                "Choose this to compare by TF, or when evaluate needs per-TF metrics.",
            ),
            _opt(
                "motif_agnostic",
                "Motif-agnostic global signal",
                "Keep the global footprint signal without splitting it by a single TF annotation.",
                "Choose this when only the global footprint matters and a TF list is not required. This does not decide the caller's method category.",
            ),
            _opt(
                "both",
                "Both annotated and global",
                "Keep both the TF annotation and the global signal.",
                "Choose this when the same footprints should be read by TF and as a global signal.",
            ),
        ],
    ),
    "Q5b": _card(
        slot="Q5b",
        q_table_field="scatac.aggregation_mode",
        question="How should scATAC-seq fragments be aggregated into pseudo-bulk? Merging every barcode without a whitelist also merges low-quality cells.",
        judgment=(
            "Ask only when the assay is scATAC-seq. "
            "A barcodes.tsv already next to the fragments still needs the user to confirm it. Finding the file is not agreement. "
            "GWAS cannot use one library-wide bulk or a merge of every barcode."
        ),
        options=[
            _opt(
                "library",
                "One library from a barcode whitelist",
                "Collapse cells to one bulk BAM with a Cell Ranger or GEO whitelist.",
                "Choose this when the cells are one library, cell types are not required, and a whitelist is available.",
            ),
            _opt(
                "by_celltype",
                "One bulk per cell type",
                "Split bulks by an h5ad obs column or by a barcode-to-cell-type table.",
                "Choose this to compare cell types, or when the goal is GWAS. Then confirm all types or a subset. Do not invent type names.",
            ),
            _opt(
                "merge_all",
                "Merge every fragment barcode",
                "Do not use a whitelist. Merge every barcode present in the fragments into one BAM.",
                "Choose this only for one population, with no cell-type labels, when the user accepts that low-quality cells are included. Confirm it on its own.",
            ),
            _opt(
                "discover_barcodes",
                "Look beside the fragments, then confirm",
                "Look for a whitelist only in the same directory. Show the path when one is found. It is used only after confirmation.",
                "Choose this when the user expects the whitelist beside the fragments but has not given the path. If none is found, return to the first three options.",
            ),
        ],
    ),
    "Q7": _card(
        slot="Q7",
        q_table_field="runtime",
        question="Where should the job run?",
        judgment="Heavy computation goes to Slurm. Local execution is only a small check. Do not run a full calling job on a login node.",
        options=[
            _opt(
                "local_debug",
                "Local smoke test",
                "Run a short command on this machine or the execution host to check paths and the command.",
                "Choose this only to confirm that the inputs and the workflow can start. Do not choose it for a whole genome or a full library.",
            ),
            _opt(
                "slurm",
                "Slurm cluster",
                "Submit to the cluster queue and run with the requested cores, memory, and time.",
                "Choose this for a real calling job, evaluate, or GWAS. Record time and memory limits with the resource question.",
            ),
        ],
    ),
    "Q9": _card(
        slot="Q9",
        q_table_field="recommend_caller.goal",
        question="What should the caller recommendation emphasize?",
        judgment=(
            "This is the recommend_caller goal, not the Q1 analysis step. "
            "Without a choice there is no caller ranking, and Integrated Score or a default balanced goal is not substituted. "
            "Integrated Score stays on the result row and is not a term in the score. "
            "The four only options use the same weight table as the prefer options: only sets that term to 1 and the other three to 0. "
            "When the user says prefer, do not change that to only. Use only when the user explicitly wants no share for the other terms. "
            "GPU, a maximum runtime, and a memory cap are hard limits. Ask them separately. They do not become these weights. "
            "When the user names two terms, the default is a preference weight on those two. Use comparison=pareto only for an explicit unweighted comparison, and comparison=lexicographic only for an explicit order."
        ),
        options=[
            _opt(
                "speed",
                "Prefer shorter runtime",
                "Time weight 0.80. The remaining 0.20 is split Accuracy:Robustness:memory = 6:2:1 (0.1333 / 0.0444 / 0.0223).",
                "Choose this when turnaround is the main limit but the other metrics still keep their 6:2:1:1 share. It is not time alone.",
            ),
            _opt(
                "speed_only",
                "Rank by runtime alone",
                "Time weight 1. Accuracy, Robustness, and memory are 0.",
                "Choose this for a shorter recorded runtime when accuracy does not enter the rank. A fast and poor method can rank first. A concrete time limit is still a separate hard constraint.",
            ),
            _opt(
                "accuracy",
                "Prefer recorded accuracy",
                "Accuracy weight 0.80. The remaining 0.20 is split Robustness:time:memory = 2:1:1 (0.10 / 0.05 / 0.05). Accuracy includes six metrics, one of which is Per-TF footprint AUPRC.",
                "Choose this for closer agreement with ChIP while the other metrics still keep their 6:2:1:1 share. Per-TF footprint AUPRC is not its own option.",
            ),
            _opt(
                "accuracy_only",
                "Rank by accuracy alone",
                "Accuracy weight 1. Robustness, time, and memory are 0. The score is still the percentile mean of the six Accuracy metrics.",
                "Choose this when only agreement with ChIP should rank methods and time and memory do not enter. It is still not the frozen Integrated Score.",
            ),
            _opt(
                "balanced",
                "Balance accuracy, robustness, time, and memory",
                "Accuracy 0.60, Robustness 0.20, time 0.10, memory 0.10. Each of the six Accuracy metrics and each of the two Robustness metrics is 0.10.",
                "Choose this when all four terms should enter the score and none is singled out. It is not Integrated Score. Do not choose it because the user said nothing. There is no balanced_only.",
            ),
            _opt(
                "robustness",
                "Prefer stability under downsampling",
                "Robustness weight 0.80. The remaining 0.20 is split Accuracy:time:memory = 6:1:1 (0.15 / 0.025 / 0.025).",
                "Choose this for a shallow library, or when stability after downsampling matters, while the other metrics still keep their 6:2:1:1 share.",
            ),
            _opt(
                "robustness_only",
                "Rank by robustness alone",
                "Robustness weight 1. Accuracy, time, and memory are 0.",
                "Choose this when the rank should reflect Depth robustness and Subsampling stability, without accuracy or resources pulling it.",
            ),
            _opt(
                "memory",
                "Prefer lower peak memory",
                "Memory weight 0.80. The remaining 0.20 is split Accuracy:Robustness:time = 6:2:1 (0.1333 / 0.0444 / 0.0223).",
                "Choose this when node memory is the main limit but the other metrics still keep their 6:2:1:1 share.",
            ),
            _opt(
                "memory_only",
                "Rank by peak memory alone",
                "Memory weight 1. Accuracy, Robustness, and time are 0.",
                "Choose this when the rank should reflect only peak memory. A concrete cap, such as 64 GB, is still a hard limit: methods over the cap are removed first, then the rest are ranked by memory.",
            ),
        ],
    ),
    "Q10": _card(
        slot="Q10",
        q_table_field="evaluate.enabled",
        question="Add evaluate against TF ChIP? The default is no.",
        judgment=(
            "Confirm this even when Q1 already chose evaluate, and give the expected runtime before the confirmation. "
            "After choosing to run it, still ask which AUPRC and where the ChIP comes from. "
            "Without ChIP, and for a cell line other than K562 or GM12878, the benchmark default evaluate cannot run."
        ),
        options=[
            _opt(
                "off",
                "Do not evaluate",
                "Stop at footprints and motifs. Do not compute AUPRC.",
                "Choose this when the user did not explicitly ask for a ChIP comparison. Do not skip this question because Q1 mentioned evaluate.",
            ),
            _opt(
                "on",
                "Run evaluate",
                "Compute AUPRC against TF ChIP. The next question chooses footprint AUPRC, peak MPBS, or both.",
                "Choose this when the user wants a ChIP comparison. Show the expected runtime first, then ask for the metric and the ChIP source.",
            ),
        ],
    ),
}

_ALIASES = {
    "q1": "Q1",
    "analysis_goal": "Q1",
    "task_goal": "Q1",
    "analysis": "Q1",
    "q2": "Q2",
    "assay": "Q2",
    "assay_type": "Q2",
    "q3": "Q3",
    "motif_metric": "Q3",
    "motif_mode": "Q3",
    "q5b": "Q5b",
    "scatac_aggregation": "Q5b",
    "aggregation": "Q5b",
    "q7": "Q7",
    "runtime": "Q7",
    "q9": "Q9",
    "priority": "Q9",
    "recommendation_preference": "Q9",
    "preference": "Q9",
    "q10": "Q10",
    "evaluate": "Q10",
    "evaluate_toggle": "Q10",
    "motif_strategy": "motif_strategy",
    "method_type": "motif_strategy",
    "method_family": "motif_strategy",
}


def prompt_fixed_choice(slot: str) -> dict[str, Any]:
    """Return one fixed-choice question, with an explanation and a judgment for each option."""
    key = _ALIASES.get(str(slot or "").strip().lower().replace("-", "_").replace(" ", "_"))
    if key == "motif_strategy":
        payload = prompt_motif_strategy()
        payload["slot"] = "motif_strategy"
        return payload
    card = _CARDS.get(key or "")
    if card is None:
        return {
            "ok": False,
            "error": f"unknown choice slot '{slot}'",
            "allowed": sorted(set(_ALIASES.values())),
        }
    return card


def prompt_analysis_goal() -> dict[str, Any]:
    """Q1: how far the analysis goes."""
    return prompt_fixed_choice("Q1")


def prompt_assay() -> dict[str, Any]:
    """Q2: DNase, ATAC, scATAC-seq, or deaminase-based assay."""
    return prompt_fixed_choice("Q2")


def prompt_recommendation_preference() -> dict[str, Any]:
    """Q9: the goal passed to recommend_caller."""
    return prompt_fixed_choice("Q9")
