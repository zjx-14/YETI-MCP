"""Pipeline stage identities (distinct from caller resource models)."""

from __future__ import annotations

from dataclasses import dataclass

# Measurable workflow stages with independent runtime semantics.
PIPELINE_STAGES = (
    "prep",
    "caller",
    "motif",
    "evaluate",
    "mpbs_peak",
    "ldsc",
    "gchromvar",
    "finemapping",
    "collect",
)


@dataclass(frozen=True)
class StageWorkloadProfile:
    stage_id: str
    workload_profile_id: str
    primary_variables: tuple[str, ...]
    notes: str


STAGE_PROFILES: dict[str, StageWorkloadProfile] = {
    "prep": StageWorkloadProfile("prep", "setup_task", ("setup_step",), "Fixed setup/download priors"),
    "caller": StageWorkloadProfile(
        "caller", "caller_assay_scale",
        ("n_reads", "n_barcodes", "n_cut_sites", "library_fraction"),
        "Uses caller resource engine models, not this registry row",
    ),
    "motif": StageWorkloadProfile("motif", "motif_parallel", ("n_tfs", "caller"), "Historical parallel motif wall"),
    "evaluate": StageWorkloadProfile(
        "evaluate", "evaluate_depth",
        ("library_fraction", "n_groups", "assay"),
        "Reevaluate / evaluate wall from step_runtime history",
    ),
    "mpbs_peak": StageWorkloadProfile(
        "mpbs_peak", "mpbs_groups",
        ("n_groups", "group_size", "n_loci", "assay"),
        "runtime_reference.json scaling",
    ),
    "ldsc": StageWorkloadProfile("ldsc", "gwas_trait", ("n_traits", "n_annotations"), "LDSC historical runs"),
    "gchromvar": StageWorkloadProfile("gchromvar", "gwas_trait", ("n_traits",), "g-chromVAR historical runs"),
    "finemapping": StageWorkloadProfile(
        "finemapping", "finemap_loci",
        ("n_loci", "locus_snps", "n_groups"),
        "Finemapping reference scaling",
    ),
    "collect": StageWorkloadProfile("collect", "transfer", ("n_outputs",), "Collect/download; prior only"),
}


def stage_model_key(stage_id: str, workload_profile_id: str, metric: str = "wall_time") -> str:
    return f"stage|{stage_id}|{workload_profile_id}|{metric}"