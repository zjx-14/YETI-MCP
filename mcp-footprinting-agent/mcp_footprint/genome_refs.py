"""Resolve genome build → FASTA, chrom.sizes, blacklist, and FIMO root from config."""

from __future__ import annotations

from .config import Config

# Canonical UCSC / NCBI assembly ids used in job params and HINT rgtdata paths.
HUMAN_BUILDS = frozenset({"hg38", "hg19"})
MOUSE_BUILDS = frozenset({"mm39", "mm10"})


def explicit_genome_build(genome: str | None) -> str | None:
    """A genome the caller actually supplied. An empty value is not hg38."""
    token = (genome or "").strip().lower().replace("_", "")
    if not token:
        return None
    aliases = {
        "hg38": "hg38",
        "grch38": "hg38",
        "hg19": "hg19",
        "grch37": "hg19",
        "hs37": "hg19",
        "mm39": "mm39",
        "grcm39": "mm39",
        "mm10": "mm10",
        "grcm38": "mm10",
    }
    return aliases.get(token)


def genome_clarification_needed() -> dict[str, str | bool | list[str]]:
    """Direct tool call with no validated genome. Does not select hg38."""
    return {
        "ok": False,
        "needs_clarification": True,
        "missing": ["genome"],
        "error": "genome is required (hg38, hg19, mm39, or mm10)",
    }


def canonical_genome_build(genome: str | None, default: str | None = None) -> str:
    """Map an explicit assembly token to hg38 | hg19 | mm39 | mm10.

    An empty value stays empty. ``human`` and ``mouse`` are not assemblies.
    ``default`` is used only when the caller passed no genome at all. An
    unrecognized token is not replaced with hg38. mm9 stays mm9.
    """
    raw = (genome or "").strip()
    if not raw:
        if not default:
            return ""
        return explicit_genome_build(default) or ""
    found = explicit_genome_build(raw)
    if found:
        return found
    token = raw.lower().replace("_", "")
    if token in {"mm9", "grcm37", "ncbim37"}:
        return token
    return ""


_EXACT_GENOME = {
    "hg38": "hg38",
    "grch38": "hg38",
    "hg19": "hg19",
    "grch37": "hg19",
    "hs37": "hg19",
    "mm39": "mm39",
    "grcm39": "mm39",
    "mm10": "mm10",
    "grcm38": "mm10",
}


def exact_genome_token(value: object) -> str | None:
    """Return a build only when the whole value is an assembly token.

    A path, directory, assay, read count, or sentence is not a genome.
    """
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text or any(ch in text for ch in "/\\ \t\n"):
        return None
    return _EXACT_GENOME.get(text.lower().replace("_", ""))


def genome_from_input_profile(profile: object) -> str | None:
    """Use the assembly recorded by input profiling, when it is a known build.

    ``inspect_inputs`` sets ``alignment.assembly`` from the chr1 length table and
    ``reference.assembly`` from the FASTA index. mm9 is recorded by that table
    and is not accepted. Any other string stays unset.
    """
    if not isinstance(profile, dict):
        return None
    alignment = profile.get("alignment")
    if isinstance(alignment, dict):
        found = exact_genome_token(alignment.get("assembly"))
        if found:
            return found
    reference = profile.get("reference")
    if isinstance(reference, dict):
        return exact_genome_token(reference.get("assembly"))
    return None


def is_mouse_build(build: str) -> bool:
    return canonical_genome_build(build) in MOUSE_BUILDS


def is_human_build(build: str) -> bool:
    return canonical_genome_build(build) in HUMAN_BUILDS


def macs_genome_size(genome: str | None, default: str = "hs") -> str:
    """MACS2 ``-g`` for a genome build.

    Human assemblies (hg38, hg19) use ``hs`` (2.7e9). Mouse assemblies
    (mm39, mm10) use ``mm`` (1.87e9). An explicit MACS2 token
    (``hs`` / ``mm`` / ``ce`` / ``dm``) or a numeric size is returned as given.
    """
    raw = (genome or "").strip()
    if not raw:
        return ""
    token = raw.lower().replace("_", "").replace(" ", "")
    if token in {"hs", "mm", "ce", "dm"}:
        return token
    if raw[:1].isdigit():
        return raw
    build = canonical_genome_build(raw)
    if build in {"mm9", "grcm37", "ncbim37"}:
        return ""
    if build in MOUSE_BUILDS:
        return "mm"
    if build in HUMAN_BUILDS:
        return "hs"
    del default
    return ""


def resolve_genome_build(cfg: Config, genome: str | None) -> tuple[str, str, str]:
    """Return (build_id, genome_fasta path, chrom_sizes path).

    An omitted build is not taken from ``cfg.genome`` and is not hg38.
    """
    build = explicit_genome_build(None if genome is None else str(genome))
    if not build:
        return "", "", ""
    if build == "hg19":
        fasta = (getattr(cfg, "genome_fasta_hg19", "") or "").strip()
        sizes = (getattr(cfg, "chrom_sizes_hg19", "") or "").strip()
        return build, fasta, sizes
    if build == "mm10":
        fasta = (getattr(cfg, "genome_fasta_mm10", "") or "").strip()
        sizes = (getattr(cfg, "chrom_sizes_mm10", "") or "").strip()
        return build, fasta, sizes
    if build == "mm39":
        fasta = (cfg.genome_fasta_mm39 or "").strip()
        sizes = (cfg.chrom_sizes_mm39 or "").strip()
        return build, fasta, sizes
    return "hg38", (cfg.genome_fasta or "").strip(), (cfg.chrom_sizes or "").strip()


def reference_label_vs_task(task_genome: str | None, reference_label: str | None) -> dict[str, Any]:
    """The site reference label does not confirm or replace a task genome.

    ``Config.genome`` names the primary FASTA slot. ``resolve_genome_build``
    uses that slot for hg38. A different explicit label on that slot conflicts
    with an hg38 task. A mouse or hg19 task reads its own file slot, so the
    primary label is not applied to it.
    """
    task = explicit_genome_build(None if task_genome is None else str(task_genome))
    label = explicit_genome_build(None if reference_label is None else str(reference_label))
    if not task:
        return {
            "task_genome": None,
            "task_genome_status": "unresolved",
            "reference_label": label or None,
            "confirmed_by_reference_label": False,
            "conflict": False,
            "blocks_genome_steps": False,
            "reason": "task genome is unresolved; the site reference label was not used",
        }
    if label and label != task and task == "hg38":
        return {
            "task_genome": task,
            "task_genome_status": "confirmed",
            "reference_label": label,
            "confirmed_by_reference_label": False,
            "conflict": True,
            "blocks_genome_steps": True,
            "reason": "primary reference files are labeled differently from the task genome",
        }
    return {
        "task_genome": task,
        "task_genome_status": "confirmed",
        "reference_label": label or None,
        "confirmed_by_reference_label": False,
        "conflict": False,
        "blocks_genome_steps": False,
        "reason": "the site reference label did not replace the task genome",
    }


def resolve_blacklist(cfg: Config, genome_build: str) -> str:
    build = explicit_genome_build(genome_build)
    if not build:
        return ""
    if build == "hg19":
        return (getattr(cfg, "blacklist_hg19", "") or cfg.blacklist or "").strip()
    if build == "mm10":
        return (getattr(cfg, "blacklist_mm10", "") or cfg.blacklist_mm39 or cfg.blacklist or "").strip()
    if build == "mm39":
        return (cfg.blacklist_mm39 or cfg.blacklist or "").strip()
    return (cfg.blacklist or "").strip()


def resolve_fimo_root(cfg: Config, genome_build: str | None) -> str:
    from .fimo_staging import canonical_fimo_root

    build = explicit_genome_build(None if genome_build is None else str(genome_build))
    if not build:
        return ""
    if build == "hg19":
        return (getattr(cfg, "fimo_root_hg19", "") or cfg.fimo_root or "").strip()
    if build == "mm10":
        return (
            getattr(cfg, "fimo_root_mm10", "")
            or cfg.fimo_root_mm39
            or cfg.fimo_root
            or ""
        ).strip()
    if build == "mm39":
        return (cfg.fimo_root_mm39 or cfg.fimo_root or "").strip()
    canon = canonical_fimo_root(cfg)
    legacy = (cfg.fimo_root or "").strip()
    # hg38: benchmark_fimo_cache.default_root is authoritative when set.
    return (canon or legacy).strip()
