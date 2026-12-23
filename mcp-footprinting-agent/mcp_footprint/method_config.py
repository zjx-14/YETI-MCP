"""Footprint-caller settings for MCP.

Defaults were copied from the pipeline config on 2026-09-23 and live in this
module. Planning a run does not open external benchmark trees or that config.
Assay, library size, and whether a ChIP BED was provided select among these
baked values. ``prepare_run`` shows the table and waits for one confirmation.
Pass ``method_config`` only for keys the user changed.

The confirmed map is written to ``{outdir}/method_config.env``. Drivers source
that file after parsing CLI flags, so it overrides both script defaults and
hardcoded registry flags.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .catalog import BenchmarkCatalog, load_catalog
from .depth_match import match_library_depth
from .experience import recorded
from .registry import normalize_assay

_FORBIDDEN = set("\n\r\x00`$\\;|&<>'\"")


@dataclass(frozen=True)
class Knob:
    key: str
    shell: str
    default: str
    help: str


def _k(key: str, shell: str, default: str, help: str) -> Knob:
    return Knob(key, shell, default, help)


# --------------------------------------------------------------------------
# User-provided methods
# --------------------------------------------------------------------------
# A user method is a complete, runnable registry entry (see registry/user_tools.yaml).
# It needs no baked parameter table: with no declared knobs it resolves to an
# empty set and is never asked about. A user may still declare knobs, either to
# expose their own tuning keys or to expose them under a familiar name.
_EXTRA_KNOBS: dict[str, tuple[Knob, ...]] = {}
_KNOWN_CALLERS: set[str] = set()


def register_method_knobs(knobs: dict[str, list[dict[str, Any]]] | None) -> None:
    """Declare per-caller knobs for user methods that opt in.

    Each item is ``{key, shell, default, help}``. An empty/absent declaration
    registers nothing, which leaves the method with an empty parameter set.
    """
    for name, items in (knobs or {}).items():
        parsed: list[Knob] = []
        for item in items:
            if not isinstance(item, dict):
                raise ValueError(f"method_knobs entry for {name!r} must be a mapping")
            missing = [f for f in ("key", "shell", "default") if f not in item]
            if missing:
                raise ValueError(
                    f"method_knobs entry for {name!r} is missing {', '.join(missing)}")
            parsed.append(_k(str(item["key"]), str(item["shell"]), str(item["default"]),
                             str(item.get("help", ""))))
        _EXTRA_KNOBS[str(name)] = tuple(parsed)


def register_known_callers(names: Any) -> None:
    """Allow callers with no baked knob table (user methods) to resolve cleanly."""
    for name in names or ():
        text = str(name or "").strip()
        if text:
            _KNOWN_CALLERS.add(text)


def reset_method_registry() -> None:
    """Drop user registrations (tests and server reloads)."""
    _EXTRA_KNOBS.clear()
    _KNOWN_CALLERS.clear()


def _knobs(canon: str) -> tuple[Knob, ...]:
    if canon in METHOD_KNOBS:
        return METHOD_KNOBS[canon]
    return _EXTRA_KNOBS.get(canon, ())


# Registry names. Algorithm knobs only — not paths, Slurm, or reference files.
METHOD_KNOBS: dict[str, tuple[Knob, ...]] = {
    "HINT": (
        _k("bias_correction", "BIAS", "0",
           "0 = off (RGT-HINT / HINT-ATAC). 1 = HINT-BC."),
    ),
    "TOBIAS": (
        _k("bindetect", "BINDETECT", "--skip-excel",
           "Extra BINDetect flags. Pipeline: --skip-excel."),
    ),
    "Wellington": (
        _k("fdr", "FDR", "0.01", "pyDNase -fdr. Pipeline tools.wellington.fdr."),
        _k("fp", "FP", "11,26,2",
           "Footprint widths range(from,to,step): 11–25 bp step 2."),
        _k("sh", "SH", "35,36,1", "Shoulder width: 35 bp. Not part of the footprint interval."),
    ),
    "DNase2TF": (
        _k("biascorrection", "BIAS", "dimer",
           "Pipeline biascorrection. dimer, not the image tetramer default."),
        _k("maxw", "MAXW", "30", "Maximum footprint width (bp)."),
        _k("minw", "MINW", "6", "Minimum footprint width (bp)."),
        _k("z_threshold", "Z_THRESHOLD", "2.0", "z-score threshold."),
        _k("fdr", "FDRS", "0.01", "FDR cutoff passed to dnase2tf (FDRs)."),
    ),
    "Neph": (
        _k("flankmin", "FLANKMIN", "3", "fp2012 --flankmin."),
        _k("flankmax", "FLANKMAX", "10", "fp2012 --flankmax."),
        _k("centermin", "CENTERMIN", "6", "fp2012 --centermin."),
        _k("centermax", "CENTERMAX", "40", "fp2012 --centermax."),
    ),
    "Footprint-tools": (
        _k("fdr_list", "FDR_LIST", "0.001,0.01,0.05", "detect --write_footprints FDRs."),
        _k("fdr_shuffle_n", "FDR_SHUFFLE_N", "100", "detect --fdr_shuffle_n."),
        _k("learn_beta_fdr", "LEARN_BETA_FDR", "0.05", "learn_beta --fdr_cutoff."),
        _k("learn_beta_exp", "LEARN_BETA_EXP", "10", "learn_beta --exp_cutoff."),
        _k("learn_dm_threads", "LEARN_DM_THREADS", "4",
           "Pipeline learn_dm_threads (driver script default was 1)."),
    ),
    "ChromBPNet": (
        _k("test_chroms", "TEST_CHROMS", "chr1 chr3 chr6", "Hold-out test chromosomes."),
        _k("valid_chroms", "VALID_CHROMS", "chr8 chr20", "Validation chromosomes."),
        _k("blacklist_slop", "BLACKLIST_SLOP", "1057", "blacklist_slop_bp."),
        _k("bias_num_samples", "BIAS_NUM_SAMPLES", "10000",
           "chrombpnet --num-samples. Pipeline 10000 (not 1e7)."),
        _k("bias_threshold_dnase", "BIAS_THRESHOLD_DNASE", "0.8", "Bias -b for DNase."),
        _k("bias_threshold_atac", "BIAS_THRESHOLD_ATAC", "0.5", "Bias -b for ATAC/scATAC."),
        _k("train_batch_size", "TRAIN_BS", "32", "train_batch_size."),
        _k("footprint_batch_size", "FP_BS", "32", "footprint_batch_size."),
        _k("fp_threshold", "FP_THRESHOLD", "0.01", "Marginal footprint threshold."),
        _k("fp_min_width", "FP_MIN_WIDTH", "1", "Minimum marginal footprint width."),
    ),
    "ACCESS-ATAC": (
        _k("fdr", "FDR", "0.01", "Emitted footprint FDR. Pipeline also stores 0.001 and 0.05."),
        _k("skip_bias_correction", "SKIP_BIAS_CORRECTION", "1",
           "1 = skip k-mer bias (deaminase benchmark). 0 requires naked_bam."),
        _k("naked_bam", "NAKED_BAM", "",
           "Naked DNA BAM for k-mer bias when SKIP_BIAS_CORRECTION=0 (method_config.env)."),
        _k("kmer", "KMER", "5", "k_mer."),
        _k("fp_window", "FP_WINDOW", "10", "fp_window."),
        _k("flank_window", "FLANK_WINDOW", "10", "flank_window."),
        _k("smooth_window", "SMOOTH_WINDOW", "3", "smooth_window."),
        _k("min_coverage", "MIN_COVERAGE", "10", "min_coverage."),
    ),
    "scPrinter": (
        _k("min_fragments", "MIN_FRAGMENTS", "50", "Cell filter: minimum fragments."),
        _k("min_tsse", "MIN_TSSE", "7", "Cell filter: minimum TSS enrichment."),
    ),
    "PIQ": (
        _k("avoid_seqbias", "AVOID_SEQBIAS", "TRUE", "Sequence-bias GP correction. Pipeline true."),
        _k("motif_parallel", "MOTIF_PARALLEL", "4", "Parallel motifs. Pipeline motif_parallel."),
        _k("purity_min", "PURITY_MIN", "0.7", "purity.cut in common.hg38.r."),
    ),
    "CENTIPEDE": (
        _k("fimo_pvalue", "PVALUE", "0.0001", "FIMO site p-value filter."),
        _k("flank", "FLANK", "100", "Analysis flank (bp)."),
    ),
    "BinDNase": (
        _k("flank", "FLANK", "98", "Motif flank (bp). Pipeline flank."),
        _k("mapq", "MAPQ", "1", "Minimum MAPQ."),
    ),
    "MILLIPEDE": (
        _k("mode", "MODE", "unsupervised",
           "unsupervised (catalog default) or supervised. Supervised still uses the genome-scope gate."),
        _k("bin_type", "BIN_TYPE", "M2", "Paper unsupervised bin type."),
        _k("flank", "FLANK", "100", "Motif flank (bp)."),
        _k("mapq", "MAPQ", "1", "Minimum MAPQ."),
    ),
    "msCentipede": (
        _k("window", "WINDOW", "128", "Binding window (bp). MCP runs the plain model."),
        _k("batch", "BATCH", "10000", "EM batch size."),
        _k("restarts", "RESTARTS", "1", "EM restarts."),
        _k("mintol", "MINTOL", "1e-6", "EM tolerance."),
        _k("max_iter", "MAXITER", "100",
           "EM iteration cap (catalog default for msCentipede). "
           "0 = omit --maxiter (stock image only). >0 needs yetifootprint/mscentipede-maxiter."),
        _k("postpr_min", "POSTPR_MIN", "0.5", "Posterior cutoff for footprints.bed."),
    ),
    "FLR": (
        _k("padlen", "PADLEN", "25", "Flank around the motif."),
        _k("max_motif_sites", "MAX_SITES", "50000",
           "Per-motif candidate cap. Pipeline 50000 (0 = no cap)."),
        _k("candidate_filter", "CANDIDATE_FILTER", "dhs", "dhs or none."),
        _k("train_peaks", "TRAIN_PEAKS", "dhs", "Mixture labels: dhs or chip."),
        _k("components", "COMPONENTS", "2", "Mixture components."),
        _k("background", "BACKGROUND", "Seq", "Background model."),
        _k("fixed_bg", "FIXED_BG", "T", "Fixed background flag."),
    ),
    "TRAIL": (
        _k("k", "K", "6", "Bias k-mer."),
        _k("scales", "SCALES", "10,20,40,80,150", "Footprint scales (bp)."),
        _k("min_confidence", "MIN_CONF", "0.02", "Minimum call confidence."),
        _k("entry_logprob", "ENTRY", "-6.0", "HSMM entry log-probability."),
    ),
    "TraceBIND": (
        _k("step12_workers", "STEP12_WORKERS", "4",
           "CPU Step 12 PSOCK workers. Pipeline [tools.tracebind] step12_workers."),
        _k("step12_serial", "STEP12_SERIAL", "0",
           "1 runs Step 12 in one process. Default 0 keeps the CPU worker pool."),
        _k("barcode_tag", "BARCODE_TAG", "CB",
           "scATAC barcode BAM tag. Ignored for bulk assays."),
        _k("mito_fdr_seeds", "MITO_FDR_SEEDS", "1:100",
           "Mito FDR permutation seeds. Pipeline default 1:100."),
        _k("skip_mito_fdr", "SKIP_MITO_FDR", "0",
           "1 skips mito FDR calibration. Finetuning and footprints still run."),
        _k("max_peaks", "MAX_PEAKS", "0",
           "0 footprints every peak. A positive integer keeps only the first N."),
    ),
}


def canonical_caller(name: str) -> str:
    from .method_identity import canonical_method_id

    mapped = canonical_method_id(name)
    if mapped and (mapped in METHOD_KNOBS or mapped in _EXTRA_KNOBS or mapped in _KNOWN_CALLERS):
        return mapped
    raw = (name or "").strip()
    if raw in METHOD_KNOBS or raw in _EXTRA_KNOBS or raw in _KNOWN_CALLERS:
        return raw
    low = raw.lower()
    for key in (*METHOD_KNOBS, *_EXTRA_KNOBS, *_KNOWN_CALLERS):
        if key.lower() == low:
            return key
    known = ", ".join(sorted(set(METHOD_KNOBS) | set(_EXTRA_KNOBS) | _KNOWN_CALLERS))
    raise KeyError(f"Unknown caller '{name}'. Known: {known}")


def _clean_value(key: str, value: object) -> str:
    text = str(value).strip()
    if not text or len(text) > 200 or any(ch in _FORBIDDEN for ch in text):
        raise ValueError(
            f"method config {key}={value!r} is empty or contains a character "
            "that cannot be passed through safely")
    return text


def _family(assay: str | None) -> str | None:
    if not assay or not str(assay).strip():
        return None
    canon = normalize_assay(str(assay).strip())
    key = canon.lower().replace("_", "-")
    if "deaminase" in key or "pseudo" in key:
        return "deaminase"
    if "scatac" in key.replace("-", ""):
        return "scATAC"
    if "atac" in key:
        return "ATAC"
    if "dnase" in key:
        return "DNase"
    return canon


def situation_for(
    caller: str,
    *,
    assay: str | None = None,
    depth: str | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    has_chip: bool = False,
) -> dict[str, Any]:
    """Pick baked settings for this assay and library. No result files are read.

    ``overrides`` holds only keys that differ from the caller default.
    ``choices`` explains what was selected, including defaults that stay put
    because the situation already matches them.
    """
    canon = canonical_caller(caller)
    family = _family(assay)
    depth_match = None
    if assay and any(v is not None for v in (n_reads, n_fragments, n_barcodes)):
        depth_match = match_library_depth(
            assay, n_reads=n_reads, n_fragments=n_fragments, n_barcodes=n_barcodes)
    bucket = depth or (depth_match or {}).get("depth")
    choices: list[dict[str, str]] = []
    overrides: dict[str, str] = {}

    if canon == "ChromBPNet" and family == "deaminase":
        return {
            "caller": canon,
            "assay": family,
            "depth": bucket,
            "depth_match": depth_match,
            "overrides": {},
            "choices": [],
            "unsupported": (
                "ChromBPNet has no deaminase parameter set. It is set up for "
                "ATAC-seq, scATAC, and DNase-seq."
            ),
            "source": "mcp_footprint.method_config",
        }

    if canon == "ChromBPNet" and family == "DNase":
        choices.append({
            "key": "bias_threshold_dnase",
            "value": "0.8",
            "reason": "DNase-seq uses bias threshold 0.8. The ATAC value 0.5 is not applied.",
        })
    elif canon == "ChromBPNet" and family in {"ATAC", "scATAC"}:
        choices.append({
            "key": "bias_threshold_atac",
            "value": "0.5",
            "reason": f"{family} uses bias threshold 0.5. The DNase value 0.8 is not applied.",
        })
    elif canon == "ChromBPNet" and family is None and assay:
        choices.append({
            "key": "bias_threshold_atac",
            "value": "0.5",
            "reason": "Unrecognized assay; the driver applies the ATAC bias threshold 0.5.",
        })

    if canon == "HINT":
        choices.append({
            "key": "rgtdata",
            "value": "references.rgtdata",
            "reason": (
                "RGT-HINT needs a complete RGT tree (data.config + "
                "<organism>/genome_<organism>.fa). Run ensure_hint_rgtdata on a "
                "networked host before prepare_run; plan_method_config reports hint_rgtdata status."
            ),
        })
    if canon == "scPrinter":
        choices.append({
            "key": "scprinter_data",
            "value": "references.scprinter_data",
            "reason": (
                "scPrinter needs the offline cache (model weights, gencode FASTA/GFF3, "
                "hg38_bias_v2.h5). Cold start: bootstrap_scprinter_offline_cache on a "
                "networked host (Apptainer + scprinter.sif). Top-up only: ensure_scprinter_cache."
            ),
        })
    if canon == "HINT" and family in {"ATAC", "scATAC", "deaminase"}:
        choices.append({
            "key": "bias_correction",
            "value": "0",
            "reason": (
                "Keep bias correction off. This assay selects the ATAC model; "
                "1 would switch on RGT-HINT bias correction (HINT-BC)."
            ),
        })

    if canon == "FLR" and has_chip:
        overrides["train_peaks"] = "chip"
        choices.append({
            "key": "train_peaks",
            "value": "chip",
            "reason": "A ChIP BED was provided, so mixture labels use chip instead of DHS.",
        })
    elif canon == "FLR":
        choices.append({
            "key": "train_peaks",
            "value": "dhs",
            "reason": "No ChIP BED was provided, so mixture labels stay on DHS.",
        })

    if canon == "MILLIPEDE":
        choices.append({
            "key": "mode",
            "value": "unsupervised",
            "reason": "Unsupervised mode. Supervised is only used when the user asks for a train/test split.",
        })

    if canon == "TraceBIND":
        choices.append({
            "key": "step12_workers",
            "value": "4",
            "reason": "CPU TraceBIND. Step 12 uses 4 workers. The GPU image is not used.",
        })
        if family == "scATAC":
            choices.append({
                "key": "barcode_tag",
                "value": "CB",
                "reason": "scATAC reads cell barcodes from the BAM. This stays on the CPU image.",
            })

    depth_note = None
    if bucket:
        depth_note = (
            f"Library depth {bucket} does not change these settings. "
            "The same parameter set is used at every depth, and it is stored in this package."
        )
    elif depth_match and depth_match.get("note"):
        depth_note = str(depth_match["note"])

    return {
        "caller": canon,
        "assay": family,
        "depth": bucket,
        "depth_match": depth_match,
        "depth_note": depth_note,
        "overrides": overrides,
        "choices": choices,
        "unsupported": None,
        "source": "mcp_footprint.method_config",
    }


def resolve_method_config(caller: str, overrides: dict | None = None) -> dict:
    """Merge user overrides onto catalog defaults.

    Raises ``KeyError`` for an unknown caller and ``ValueError`` for an unknown
    key or an unsafe value.
    """
    canon = canonical_caller(caller)
    knobs = _knobs(canon)
    by_key = {knob.key: knob for knob in knobs}
    raw = overrides or {}
    unknown = sorted(str(k) for k in raw if str(k) not in by_key)
    if unknown:
        known = ', '.join(knob.key for knob in knobs) or "(this method declares no method_config keys)"
        raise ValueError(
            f"unknown method config key(s) for {canon}: {', '.join(unknown)}. "
            f"Known: {known}")
    values: dict[str, str] = {}
    shell: dict[str, str] = {}
    changed: list[str] = []
    for knob in knobs:
        if knob.key in raw:
            values[knob.key] = _clean_value(knob.key, raw[knob.key])
            if values[knob.key] != knob.default:
                changed.append(knob.key)
        else:
            values[knob.key] = knob.default
        shell[knob.shell] = values[knob.key]
    return {
        "caller": canon,
        "values": values,
        "shell": shell,
        "changed": changed,
        "parameters": [
            {
                "key": knob.key,
                "default": knob.default,
                "value": values[knob.key],
                "help": knob.help,
            }
            for knob in knobs
        ],
    }


def method_config_env_text(shell: dict[str, str]) -> str:
    """Shell assignments. Keys are the driver variable names."""
    lines = [
        "# Written by prepare_run. Drivers source this after CLI parsing.",
        "# Pipeline defaults unless the user changed a key in method_config.",
    ]
    for key in sorted(shell):
        if not key.isidentifier() or not key.isupper():
            raise ValueError(f"refusing shell variable {key!r}")
        val = shell[key]
        if val == "" and key in ("NAKED_BAM",):
            continue
        lines.append(f"{key}={shlex.quote(val)}")
    return "\n".join(lines) + "\n"


def plan_method_config(
    caller: str,
    overrides: dict | None = None,
    *,
    confirmed: bool = False,
    assay: str | None = None,
    depth: str | None = None,
    n_reads: float | None = None,
    n_fragments: float | None = None,
    n_barcodes: float | None = None,
    has_chip: bool = False,
    catalog: BenchmarkCatalog | None = None,
) -> dict:
    """Select baked settings for this situation, then wait for one confirmation.

    User ``overrides`` replace a situation pick. Recorded time, memory, and
    accuracy come from the baked catalog. Nothing is read from external result trees.
    """
    try:
        situation = situation_for(
            caller,
            assay=assay,
            depth=depth,
            n_reads=n_reads,
            n_fragments=n_fragments,
            n_barcodes=n_barcodes,
            has_chip=has_chip,
        )
    except KeyError as exc:
        return {"ok": False, "error": str(exc), "needs_confirmation": False}
    if situation.get("unsupported"):
        return {
            "ok": False,
            "error": situation["unsupported"],
            "needs_confirmation": False,
            "caller": situation["caller"],
            "situation": situation,
            "source": situation["source"],
        }
    merged = dict(situation["overrides"])
    merged.update(overrides or {})
    try:
        resolved = resolve_method_config(caller, merged)
    except KeyError as exc:
        return {"ok": False, "error": str(exc), "needs_confirmation": False}
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "needs_confirmation": False,
                "caller": caller}
    # A complete user method may declare no knobs. There is then nothing to show
    # or confirm, so the method-config question is skipped rather than asked empty.
    needs = not confirmed and bool(resolved["parameters"])
    baked = catalog
    if baked is None:
        path = Path(__file__).resolve().parents[1] / "data" / "benchmark_catalog.json"
        try:
            baked = load_catalog(path)
        except (OSError, ValueError):
            baked = None
    return {
        "ok": True,
        "caller": resolved["caller"],
        "needs_confirmation": needs,
        "confirmed": bool(confirmed),
        "changed": resolved["changed"],
        "parameters": resolved["parameters"],
        "values": resolved["values"],
        "shell": resolved["shell"],
        "situation": situation,
        "choices": situation["choices"],
        "experience": recorded(
            resolved["caller"], assay, situation.get("depth"), baked),
        "source": situation["source"],
        "next": (
            "Show parameters and choices to the user. Do not ask them to choose each setting. "
            "Re-call with confirm_method_config=True to accept these values, or "
            "method_config={only keys they edit} plus confirm_method_config=True."
            if needs else
            "Method config confirmed."
        ),
    }


def confirmed_env(caller: str, overrides: dict | None = None) -> str:
    """Env file body for a confirmed config.

    Empty when the caller is unknown, or when the caller declares no keys (a
    complete user method) — so no empty ``method_config.env`` is written.
    """
    plan = plan_method_config(caller, overrides, confirmed=True)
    if not plan.get("ok") or not plan.get("shell"):
        return ""
    return method_config_env_text(plan["shell"])
