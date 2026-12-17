"""Propose / gate genomic range (partial genome + supervised chrom split).

Every BAM-consuming caller runs ``run_prepare_inputs.sh`` first. Passing
``chroms`` there subsets BAM + peaks so *all* methods can smoke-test on a
chromosome list.

Train/test hold-out (validation) is asked **only** when the caller actually needs it:
  • BinDNase — always (pipeline supervised)
  • MILLIPEDE — only when ``mode=supervised`` (pipeline default is unsupervised)

Defaults mirror ``benchmark/pipeline/config.global.toml`` — see
``docs/confirmation_defaults.md``.

Mirrors ``shift_plan`` / ``tf_scope``:

  plan_genome_scope(...)  → proposal the agent shows the user
  prepare_run(...)        → refuses until the user confirms a mode
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable

# From [tools.bindnase] / [tools.millipede] in config.global.toml (and driver shells).
DEFAULT_TRAIN_CHROMS = (
    "chr1,chr2,chr3,chr4,chr5,chr6,chr7,chr8,chr9,chr10,chr11,chr12,"
    "chr13,chr14,chr15,chr16"
)
DEFAULT_TEST_CHROMS = "chr17,chr18,chr19,chr20,chr21,chr22,chrX"
# chr1–22,X. BinDNase cross_cell trains on this set and predicts on this set.
FULL_GENOME_CHROMS = DEFAULT_TRAIN_CHROMS + "," + DEFAULT_TEST_CHROMS
# ChIP-seq shipped for those two lines. cross_cell is opt-in; neither is a default.
PROVIDED_TRAIN_CELLS = ("K562", "GM12878")

# Always needs train/test (pipeline [tools.bindnase] is supervised).
_ALWAYS_SPLIT_CALLERS = {"BinDNase"}
# Optional supervised mode; pipeline default mode=unsupervised → no split ask.
_OPTIONAL_SPLIT_CALLERS = {"MILLIPEDE"}
_SMOKE_CHROMS = "chr20"  # matches scPrinter / peak-calling smoke docs in MCP


def parse_chrom_csv(value: str | None) -> list[str]:
    """Split a comma list; treat empty / ``{placeholder}`` as unset."""
    if value is None:
        return []
    v = str(value).strip()
    if not v or v.startswith("{"):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in v.split(","):
        c = part.strip()
        if not c or c in seen:
            continue
        seen.add(c)
        out.append(c)
    return out


def chroms_csv(chroms: Iterable[str]) -> str:
    return ",".join(c for c in chroms if c)


def union_chroms(*groups: Iterable[str]) -> str:
    seen: set[str] = set()
    out: list[str] = []
    for group in groups:
        for c in group:
            if c and c not in seen:
                seen.add(c)
                out.append(c)
    return chroms_csv(out)


def normalize_millipede_mode(value: str | None) -> str:
    """Pipeline default: unsupervised. Unsubstituted placeholders → unsupervised."""
    if value is None:
        return "unsupervised"
    v = str(value).strip().lower().replace("-", "_")
    if not v or v.startswith("{"):
        return "unsupervised"
    if v in ("supervised", "supervise", "chip"):
        return "supervised"
    if v in ("unsupervised", "unsupervise", "paper", "m2"):
        return "unsupervised"
    return v


def needs_train_test_split(
    caller: str | None,
    info: dict[str, Any] | None = None,
    *,
    millipede_mode: str | None = None,
) -> bool:
    """True when genome gate should offer / inject train_chroms + test_chroms."""
    name = (caller or "").strip()
    if name in _ALWAYS_SPLIT_CALLERS:
        return True
    if name in _OPTIONAL_SPLIT_CALLERS:
        return normalize_millipede_mode(millipede_mode) == "supervised"
    strategy = str((info or {}).get("strategy") or "").lower()
    return strategy == "supervised"


def caller_is_supervised(
    caller: str | None,
    info: dict[str, Any] | None = None,
    *,
    millipede_mode: str | None = None,
) -> bool:
    """Alias for needs_train_test_split (kept for call sites / tests)."""
    return needs_train_test_split(caller, info, millipede_mode=millipede_mode)


def normalize_genome_mode(value: str | None) -> str | None:
    if value is None:
        return None
    v = str(value).strip().lower().replace("-", "_")
    if not v or v.startswith("{"):
        return None
    aliases = {
        "full": "full_genome",
        "all": "full_genome",
        "genome": "full_genome",
        "full_genome": "full_genome",
        "partial": "chrom_list",
        "chroms": "chrom_list",
        "chrom_list": "chrom_list",
        "list": "chrom_list",
        "region": "chrom_list",
        "supervised": "supervised_split",
        "supervised_split": "supervised_split",
        "split": "supervised_split",
        "train_test": "supervised_split",
        "smoke": "smoke",
        "toy": "smoke",
        "cross_cell": "cross_cell",
        "transfer": "cross_cell",
        "crosscell": "cross_cell",
    }
    return aliases.get(v, v)


def normalize_train_cell(value: str | None) -> tuple[str | None, str | None]:
    """Map an explicit cross-cell choice to K562 or GM12878.

    Unset returns ``(None, None)``. Any other name is an error and is not
    rewritten to K562.
    """
    if value is None:
        return None, None
    raw = str(value).strip()
    if not raw or raw.startswith("{"):
        return None, None
    key = "".join(ch for ch in raw.upper() if ch.isalnum())
    if key == "K562":
        return "K562", None
    if key == "GM12878":
        return "GM12878", None
    return None, (
        "train_cell must be K562 or GM12878, the two lines with provided "
        "ChIP-seq. Other names are not rewritten to K562."
    )


def _assay_dataset_suffix(assay: str | None) -> str:
    key = (assay or "").strip().lower().replace("_", "-")
    if key in ("dnase-seq", "dnase", "dnaseq"):
        return "DNase"
    if key in ("atac-seq", "atac"):
        return "ATAC"
    return ""


def provided_cross_cell_inputs(cfg: Any, cell: str, assay: str | None) -> dict[str, str]:
    """ChIP-seq plus same-assay BAM and peaks already on disk for one train cell.

    Does not download. scATAC and deaminase have no bulk BAM to attach here;
    only the ChIP-seq path is filled, and the caller still supplies train_bam
    and train_peaks.
    """
    chip_map = getattr(cfg, "chip_bed_map", {}) or {}
    out = {
        "train_cell": cell,
        "train_chip_bed": str(chip_map.get(cell) or ""),
        "train_bam": "",
        "train_peaks": "",
        "dataset": "",
    }
    suffix = _assay_dataset_suffix(assay)
    if not suffix:
        return out
    name = f"{cell}_{suffix}"
    out["dataset"] = name
    from .benchmark_data import resolve_dataset

    resolved = resolve_dataset(cfg, name, fetch=False)
    out["train_bam"] = str(resolved.bam or "")
    out["train_peaks"] = str(resolved.peaks or "")
    return out


def observed_chroms_from_peaks(peaks: str | Path | None, *, limit: int = 64) -> list[str]:
    """Unique chromosome names from a BED/narrowPeak (col1), best-effort."""
    if not peaks:
        return []
    p = Path(peaks)
    if not p.is_file():
        return []
    out: list[str] = []
    seen: set[str] = set()
    try:
        with p.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip() or line.startswith("#") or line.startswith("track"):
                    continue
                chrom = line.split("\t", 1)[0].strip()
                if not chrom or chrom in seen:
                    continue
                seen.add(chrom)
                out.append(chrom)
                if len(out) >= limit:
                    break
    except OSError:
        return []
    return out


def validate_supervised_split(train: list[str], test: list[str]) -> list[str]:
    """Return error messages; empty list means OK."""
    errs: list[str] = []
    if not train:
        errs.append("train_chroms is empty")
    if not test:
        errs.append("test_chroms is empty")
    overlap = sorted(set(train) & set(test))
    if overlap:
        errs.append(f"train and test chromosomes overlap: {','.join(overlap)}")
    return errs


def _choices(needs_split: bool) -> list[dict[str, Any]]:
    choices: list[dict[str, Any]] = [
        {
            "genome_mode": "full_genome",
            "meaning": "Run on the full BAM/peaks (no --chroms subset)."
            + (" Inject catalog default train chr1–16 / test chr17–22,X."
               if needs_split else ""),
        },
        {
            "genome_mode": "smoke",
            "chroms": None if needs_split else _SMOKE_CHROMS,
            "train_chroms": "chr1,chr2" if needs_split else None,
            "test_chroms": "chr22" if needs_split else None,
            "meaning": (
                "Smoke: supervised train=chr1,chr2 test=chr22 (prep chroms=union)."
                if needs_split else
                f"Smoke: restrict prep to {_SMOKE_CHROMS}."
            ),
        },
        {
            "genome_mode": "chrom_list",
            "meaning": "Pass chroms='chrA,chrB' — prep subsets BAM+peaks for every caller.",
        },
    ]
    if needs_split:
        choices.append({
            "genome_mode": "supervised_split",
            "train_chroms": DEFAULT_TRAIN_CHROMS,
            "test_chroms": DEFAULT_TEST_CHROMS,
            "meaning": "Custom train_chroms + test_chroms (validation = hold-out); "
                       "prep --chroms is their union. Defaults = catalog table.",
        })
        choices.append({
            "genome_mode": "cross_cell",
            "chrom_mode": "cross_cell",
            "default": False,
            "train_cell": list(PROVIDED_TRAIN_CELLS),
            "meaning": (
                "Optional. Not the default. Pick train_cell='K562' or 'GM12878' "
                "to fit on that line's provided ChIP-seq, then score this BAM. "
                "Training and prediction both use chr1–22,X. There is no hold-out."
            ),
        })
    return choices


def _resolve_effective(
    *,
    mode: str,
    chrom_list: list[str],
    train: list[str],
    test: list[str],
    needs_split: bool,
) -> dict[str, Any]:
    errors: list[str] = []
    out_chroms = ""
    out_train = ""
    out_test = ""
    rationale = ""
    chrom_mode = "holdout"

    if mode == "smoke":
        if needs_split:
            out_train = "chr1,chr2"
            out_test = "chr22"
            out_chroms = union_chroms(
                parse_chrom_csv(out_train), parse_chrom_csv(out_test))
            rationale = "smoke supervised split train=chr1,chr2 test=chr22"
        else:
            out_chroms = _SMOKE_CHROMS
            rationale = f"smoke chroms={_SMOKE_CHROMS}"
    elif mode == "chrom_list":
        if not chrom_list:
            errors.append("chrom_list mode requires chroms='chrA,chrB,...'")
        out_chroms = chroms_csv(chrom_list)
        if needs_split:
            out_train = chroms_csv(train) if train else DEFAULT_TRAIN_CHROMS
            out_test = chroms_csv(test) if test else DEFAULT_TEST_CHROMS
            errors.extend(validate_supervised_split(
                parse_chrom_csv(out_train), parse_chrom_csv(out_test)))
        rationale = f"partial genome chroms={out_chroms}"
    elif mode == "supervised_split":
        if not needs_split:
            errors.append(
                "supervised_split only applies to BinDNase or MILLIPEDE "
                "mode=supervised (catalog MILLIPEDE default is unsupervised)")
        out_train = chroms_csv(train) if train else DEFAULT_TRAIN_CHROMS
        out_test = chroms_csv(test) if test else DEFAULT_TEST_CHROMS
        errors.extend(validate_supervised_split(
            parse_chrom_csv(out_train), parse_chrom_csv(out_test)))
        out_chroms = union_chroms(
            parse_chrom_csv(out_train), parse_chrom_csv(out_test))
        rationale = f"supervised split train={out_train} test={out_test}"
    elif mode == "cross_cell":
        if not needs_split:
            errors.append(
                "cross_cell only applies to BinDNase "
                "(MILLIPEDE catalog default is unsupervised and genome-wide)")
        chrom_mode = "cross_cell"
        out_train = FULL_GENOME_CHROMS
        out_test = FULL_GENOME_CHROMS
        out_chroms = ""
        rationale = (
            "Optional cross-cell: fit on the provided K562 or GM12878 ChIP-seq "
            f"across {FULL_GENOME_CHROMS} and predict on this BAM across the same "
            "chromosomes. Not the default hold-out."
        )
    else:  # full_genome
        out_chroms = chroms_csv(chrom_list) if chrom_list else ""
        if needs_split:
            out_train = chroms_csv(train) if train else DEFAULT_TRAIN_CHROMS
            out_test = chroms_csv(test) if test else DEFAULT_TEST_CHROMS
            errors.extend(validate_supervised_split(
                parse_chrom_csv(out_train), parse_chrom_csv(out_test)))
        rationale = (
            f"partial genome chroms={out_chroms}" if out_chroms else
            "full genome (no chrom subset)"
        ) + ("; catalog default train/test" if needs_split and not train else "")

    return {
        "proposed_genome_mode": mode,
        "genome_mode": mode,
        "chroms": out_chroms,
        "train_chroms": out_train,
        "test_chroms": out_test,
        "chrom_mode": chrom_mode,
        "errors": errors,
        "rationale": rationale,
    }


def plan_genome_scope(
    *,
    caller: str | None = None,
    caller_info: dict[str, Any] | None = None,
    peaks: str | None = None,
    genome_mode: str | None = None,
    chroms: str | None = None,
    train_chroms: str | None = None,
    test_chroms: str | None = None,
    millipede_mode: str | None = None,
    train_cell: str | None = None,
    cross_cell_sources_supplied: bool = False,
    confirm_genome_scope: bool = False,
    skip_genome_scope_check: bool = False,
) -> dict[str, Any]:
    """Build a genomic-range plan for the agent/user to confirm.

    Returns ``needs_confirmation``, ``proposed_genome_mode``, ``chroms``,
    ``train_chroms``, ``test_chroms``, ``choices``, ``rationale``.
    """
    info = caller_info or {}
    mp_mode = normalize_millipede_mode(millipede_mode)
    needs_split = needs_train_test_split(caller, info, millipede_mode=mp_mode)
    observed = observed_chroms_from_peaks(peaks)
    mode_in = normalize_genome_mode(genome_mode)
    chrom_list = parse_chrom_csv(chroms)
    train = parse_chrom_csv(train_chroms)
    test = parse_chrom_csv(test_chroms)
    choices = _choices(needs_split)
    questions = [
        "Full genome, or restrict to a chromosome list (faster smoke / debug)?",
    ]
    if needs_split:
        questions.append(
            "Default is the hold-out: train chr1–16 / test chr17–22,X on this sample. "
            "Optionally choose cross_cell with train_cell='K562' or 'GM12878' "
            "to train on that provided ChIP-seq and predict on this BAM, both "
            "across chr1–22,X."
        )
    warnings: list[str] = []
    if (caller or "").strip() == "MILLIPEDE" and mp_mode == "unsupervised":
        warnings.append(
            "MILLIPEDE catalog default mode=unsupervised — train/test not required "
            "(set millipede_mode='supervised' to enable ChIP hold-out)."
        )
    if needs_split and observed and len(observed) < 2:
        warnings.append(
            f"peaks span only {len(observed)} chromosome(s) ({','.join(observed)}); "
            "supervised hold-out needs ≥2 chromosomes."
        )

    base = {
        "gated": True,
        "caller": caller,
        "supervised": needs_split,
        "needs_train_test_split": needs_split,
        "millipede_mode": mp_mode if (caller or "").strip() == "MILLIPEDE" else None,
        "observed_chroms": observed,
        "choices": choices,
        "questions": questions,
    }

    cell, cell_err = normalize_train_cell(train_cell)
    choice_errors: list[str] = [cell_err] if cell_err else []
    if cell and mode_in not in (None, "cross_cell"):
        choice_errors.append(
            "train_cell selects cross_cell. It is not combined with "
            f"genome_mode={mode_in}."
        )

    if mode_in is None:
        if cell:
            mode = "cross_cell"
        elif needs_split and (train or test):
            mode = "supervised_split"
        elif chrom_list:
            mode = "chrom_list"
        else:
            mode = "full_genome"
    else:
        mode = mode_in

    resolved = _resolve_effective(
        mode=mode,
        chrom_list=chrom_list,
        train=train,
        test=test,
        needs_split=needs_split,
    )
    resolved["train_cell"] = cell or ""
    errors = choice_errors + list(resolved.get("errors") or [])
    if (
        mode == "cross_cell"
        and not cell
        and not cross_cell_sources_supplied
        and not errors
    ):
        errors.append(
            "cross_cell is optional. Choose train_cell='K562' or 'GM12878' "
            "(provided ChIP-seq; train and predict on chr1–22,X), or pass "
            "train_bam, train_peaks, and train_chip_bed."
        )
    if mode == "cross_cell" and (train or test):
        warnings.append(
            "cross_cell trains and predicts on chr1–22,X. "
            "train_chroms and test_chroms are not used."
        )

    if needs_split and observed and not errors:
        t_set = set(parse_chrom_csv(resolved["train_chroms"]))
        e_set = set(parse_chrom_csv(resolved["test_chroms"]))
        obs = set(observed)
        if t_set and not (t_set & obs):
            warnings.append(
                "none of train_chroms appear in peaks; driver may rewrite the split.")
        if e_set and not (e_set & obs):
            warnings.append(
                "none of test_chroms appear in peaks; driver may rewrite the split.")

    if skip_genome_scope_check:
        return {
            **base,
            **resolved,
            "needs_confirmation": False,
            "confirmed": True,
            "skipped": True,
            "warnings": warnings + errors,
            "rationale": "genome-scope check skipped (automation).",
        }

    if errors:
        return {
            **base,
            **resolved,
            "needs_confirmation": True,
            "confirmed": False,
            "ok": False,
            "error": "; ".join(errors),
            "warnings": warnings + errors,
            "rationale": "Invalid genome scope: " + "; ".join(errors),
        }

    explicit_chroms = bool(chrom_list)
    explicit_split = bool(train and test)
    mode_was_set = mode_in is not None

    if mode == "smoke":
        confirmed = True
    elif mode == "chrom_list":
        confirmed = explicit_chroms
    elif mode == "supervised_split":
        confirmed = mode_was_set or explicit_split or confirm_genome_scope
    elif mode == "cross_cell":
        confirmed = bool(cell or cross_cell_sources_supplied)
    else:  # full_genome
        confirmed = bool(confirm_genome_scope or explicit_chroms)

    if not confirmed:
        return {
            **base,
            **resolved,
            "needs_confirmation": True,
            "confirmed": False,
            "warnings": warnings,
            "rationale": (
                "Genomic range not confirmed. Show choices; then re-call with "
                "confirm_genome_scope=True (full), chroms='…', genome_mode='smoke'"
                + (", or train_chroms/test_chroms" if needs_split else "")
                + "."
            ),
            "next": (
                "Ask the user: full genome vs partial chroms"
                + (" vs train/test split" if needs_split else "")
                + ". Then prepare_run(..., confirm_genome_scope=True) or chroms=..."
                + (" / train_chroms=... + test_chroms=..." if needs_split else "")
                + "."
            ),
        }

    return {
        **base,
        **resolved,
        "needs_confirmation": False,
        "confirmed": True,
        "warnings": warnings,
        "rationale": resolved.get("rationale") or f"genome_mode={mode}",
    }
