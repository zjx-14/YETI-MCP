"""Benchmark-trained resource prediction (wall time and peak memory).

Training uses individual successful execution rows only. Consumers fall back
to the legacy depth-curve estimator when no promoted model exists.
"""

from .fit_all import fit_all_models, refit_track_b
from .operational import (
    ingest_memory_runtime_candidate,
    persist_operational_record,
    promote_verified_memory_candidate,
    verify_memory_runtime_candidate,
)
from .operational_update import maybe_refit_track_b_after_ingest, operational_learning_gain_report
from .consumer_api import hierarchical_resource_bundle, shared_resource_prediction
from .hierarchy import hierarchy_manifest
from .predict import predict_resources
from .runtime_collector import maybe_collect_operational_runtime
from .profiles import PROFILE_REGISTRY, resolve_profile
from .registry_store import load_model_registry, registry_path
from .train import train_all, training_record_path

__all__ = [
    "PROFILE_REGISTRY",
    "load_model_registry",
    "fit_all_models",
    "refit_track_b",
    "persist_operational_record",
    "ingest_memory_runtime_candidate",
    "maybe_collect_operational_runtime",
    "maybe_refit_track_b_after_ingest",
    "operational_learning_gain_report",
    "hierarchical_resource_bundle",
    "hierarchy_manifest",
    "shared_resource_prediction",
    "predict_resources",
    "registry_path",
    "resolve_profile",
    "train_all",
    "training_record_path",
]