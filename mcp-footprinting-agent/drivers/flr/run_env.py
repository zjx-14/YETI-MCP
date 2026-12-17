"""Serialized FLR run environment for motif tasks (written after common phase)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass
class FlrRunEnv:
    """Fields required by ``motif_worker`` (parity with ``flr_run_env.sh`` exports)."""

    bam: str
    peak: str
    ref: str
    outdir: str
    fimo_in_abs: str
    chrom_allow: str
    flr_filter_to_bam_chroms: str
    flr_padlen: str
    flr_max_motif_sites: str
    flr_components: str
    flr_background: str
    flr_fixed_bg: str
    flr_assay: str
    flr_atac_shift: str
    flr_root_in_image: str
    flr_sif: str
    rscript_bin: str
    flr_r_pipeline: str
    vendor_dir: str
    metrics_dir: str
    motif_metrics_tsv: str
    motif_metrics_lock: str
    failed_motifs_tsv: str
    failed_motifs_lock: str
    flr_extra_bind: str
    flr_archive_motif_work: str
    flr_mixturemodel_r: str
    flr_seqbias_txt: str
    flr_rebuild_pl: str
    per_job_threads: str = "1"
    flr_pretrained_model_root: str = ""
    flr_pretrained_required: str = "0"
    flr_r_apply_pipeline: str = ""
    flr_atac_shift_plus: str = ""
    flr_atac_shift_minus: str = ""
    # Mixture training: peakbed.tsv from sample DHS/peaks (default); TF ChIP if flr_train_peaks=chip.
    flr_chip_bed: str = ""
    flr_train_peaks: str = "dhs"
    flr_candidate_filter: str = "dhs"

    def path_outdir(self) -> Path:
        return Path(self.outdir)

    @classmethod
    def load(cls, path: Path) -> FlrRunEnv:
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(**data)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")


def load_flr_run_env(outdir: Path) -> FlrRunEnv:
    p = outdir / "_work" / "flr_run_env.json"
    if not p.is_file():
        raise FileNotFoundError(f"Missing {p} — run FLR common phase first")
    return FlrRunEnv.load(p)


def common_request_path(outdir: Path) -> Path:
    return outdir / "_work" / "flr_common_request.json"


def write_common_request(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
