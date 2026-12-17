"""Forward benchmark Click subcommands onto ``runners/run_*_benchmark.py``.

The sets below are the option names of those runners. They are not a second
implementation of the commands. A token that the runner does not define is
rejected here so it is never interpolated into the shell; the runner still
validates values.
"""

from __future__ import annotations

import shlex

# Flags that take no value on the original Click commands.
FLAG_ONLY: frozenset[str] = frozenset({
    "--collect-only",
    "--inspect-only",
    "--dry-run",
    "--no-invalidate",
    "--force-rebuild",
    "--no-reconcile",
    "--force-neph-core",
    "--run",
    "--no-run",
    "--collect",
    "--no-collect",
    "--progress",
    "--no-progress",
})

_COMMON = frozenset({"--global-config", "--samples-dir", "--sample", "--profile"})
_RUN = _COMMON | frozenset({"--down-sampling-pct", "--seed", "--phase"})
_ENSURE_CORE = _COMMON | frozenset({
    "--collect-only", "--inspect-only", "--format",
    "--run", "--no-run", "--collect", "--no-collect",
})
_ENSURE_DRY = _ENSURE_CORE | frozenset({
    "--dry-run", "--no-invalidate", "--progress", "--no-progress",
})
_GT = frozenset({"--global-config", "--cell-line", "--tf-list", "--force-rebuild"})

# Short options the benchmark Click commands accept. Values are the long form.
SHORT_OPTIONS: dict[str, str] = {
    "-g": "--global-config",
    "-d": "--samples-dir",
    "-s": "--sample",
}

# (slug, subcommand) → flags Click declares multiple=True.
REPEATABLE_OPTIONS: dict[tuple[str, str], frozenset[str]] = {
    ("bindnase", "ensure"): frozenset({"--sample"}),
    ("chrombpnet", "ensure"): frozenset({"--sample"}),
    ("flr", "ensure"): frozenset({"--sample"}),
    ("millipede", "ensure"): frozenset({"--sample"}),
    ("neph", "ensure"): frozenset({"--sample"}),
    ("piq", "ensure"): frozenset({"--sample"}),
    ("access_atac", "build-gt-cache"): frozenset({"--cell-line"}),
    ("chrombpnet", "build-gt-cache"): frozenset({"--cell-line"}),
    ("dnase2tf", "build-gt-cache"): frozenset({"--cell-line"}),
    ("footprint_tools", "build-gt-cache"): frozenset({"--cell-line"}),
    ("hint", "build-gt-cache"): frozenset({"--cell-line"}),
    ("scprinter", "build-gt-cache"): frozenset({"--cell-line"}),
    ("wellington", "build-gt-cache"): frozenset({"--cell-line"}),
}

# Click.Choice sets parsed from the live runners at fa2921f.
# The second element is the source ``case_sensitive`` keyword.
# None means the decorator omitted it; membership is then exact.
# tests/test_pipeline_click_parity.py re-parses the runner sources and fails
# if this table drifts from those decorators.
OPTION_CHOICES: dict[tuple[str, str, str], tuple[tuple[str, ...], bool | None]] = {
    ('access_atac', 'run', '--phase'): (('all', 'evaluate'), False),
    ('access_atac', 'ensure', '--format'): (('text', 'tsv'), None),
    ('access_atac', 'build-gt-cache', '--cell-line'): (('K562', 'GM12878'), True),
    ('bindnase', 'plan', '--chrom-mode'): (('holdout', 'cross_cell'), None),
    ('bindnase', 'run', '--phase'): (('all', 'prep', 'caller', 'motif', 'motifs', 'evaluate'), False),
    ('bindnase', 'run', '--chrom-mode'): (('holdout', 'cross_cell'), None),
    ('bindnase', 'collect', '--chrom-mode'): (('holdout', 'cross_cell'), None),
    ('bindnase', 'ensure', '--format'): (('text', 'tsv'), None),
    ('bindnase', 'ensure', '--chrom-mode'): (('holdout', 'cross_cell'), None),
    ('centipede', 'run', '--phase'): (('all', 'prep', 'motifs', 'evaluate'), False),
    ('centipede', 'ensure', '--format'): (('text', 'tsv'), None),
    ('chrombpnet', 'run', '--phase'): (('all', 'evaluate'), False),
    ('chrombpnet', 'ensure', '--format'): (('text', 'tsv'), None),
    ('chrombpnet', 'build-gt-cache', '--cell-line'): (('K562', 'GM12878'), True),
    ('dnase2tf', 'run', '--step'): (('ldsc', 'gchromvar'), None),
    ('dnase2tf', 'run', '--phase'): (('all', 'evaluate'), False),
    ('dnase2tf', 'ensure', '--format'): (('text', 'tsv'), None),
    ('dnase2tf', 'build-gt-cache', '--cell-line'): (('K562', 'GM12878'), True),
    ('flr', 'run', '--phase'): (('all', 'prep', 'caller', 'motif', 'motifs', 'evaluate'), False),
    ('flr', 'ensure', '--format'): (('text', 'tsv'), None),
    ('footprint_tools', 'run', '--phase'): (('all', 'evaluate', 'post', 'paper_fdr01', 'canonical_fdr01'), None),
    ('footprint_tools', 'ensure', '--format'): (('text', 'tsv'), None),
    ('footprint_tools', 'build-gt-cache', '--cell-line'): (('K562', 'GM12878'), True),
    ('hint', 'run', '--phase'): (('all', 'caller', 'evaluate', 'post', 'mpbs_tc', 'mpbs_peak'), None),
    ('hint', 'ensure', '--format'): (('text', 'tsv'), None),
    ('hint', 'build-gt-cache', '--cell-line'): (('K562', 'GM12878'), True),
    ('millipede', 'run', '--phase'): (('all', 'prep', 'caller', 'motif', 'motifs', 'evaluate'), False),
    ('millipede', 'ensure', '--format'): (('text', 'tsv'), None),
    ('mscentipede', 'run', '--phase'): (('all', 'prep', 'caller', 'motif', 'motifs', 'evaluate', 'import'), False),
    ('mscentipede', 'triage', '--format'): (('text', 'tsv'), None),
    ('mscentipede', 'ensure', '--format'): (('text', 'tsv'), None),
    ('neph', 'run', '--step'): (('all', 'neph', 'caller'), False),
    ('neph', 'run', '--phase'): (('all', 'evaluate'), False),
    ('neph', 'ensure', '--format'): (('text', 'tsv'), None),
    ('peaks_fimo', 'run', '--phase'): (('all', 'caller', 'evaluate'), False),
    ('piq', 'run', '--phase'): (('all', 'prep', 'motifs', 'evaluate'), False),
    ('piq', 'ensure', '--format'): (('text', 'tsv'), None),
    ('scprinter', 'run', '--phase'): (('all', 'encode_cpu', 'encode_gpu', 'print', 'export', 'post'), None),
    ('scprinter', 'ensure', '--format'): (('text', 'tsv'), None),
    ('scprinter', 'build-gt-cache', '--cell-line'): (('K562', 'GM12878'), True),
    ('tobias', 'run', '--phase'): (('all', 'evaluate'), False),
    ('tobias', 'ensure', '--format'): (('text', 'tsv'), None),
    ('tracebind', 'run', '--phase'): (('all', 'prep', 'caller', 'caller_step12', 'motif', 'motifs', 'evaluate'), False),
    ('tracebind', 'ensure', '--format'): (('text', 'tsv'), None),
    ('wellington', 'run', '--phase'): (('all', 'evaluate'), False),
    ('wellington', 'ensure', '--format'): (('text', 'tsv'), None),
    ('wellington', 'build-gt-cache', '--cell-line'): (('K562', 'GM12878'), True),
}


def _with(*extra: str, base: frozenset[str] = _COMMON) -> frozenset[str]:
    return base | frozenset(extra)


# slug → subcommand → long options the runner accepts.
RUNNER_OPTIONS: dict[str, dict[str, frozenset[str]]] = {
    "hint": {
        "plan": _with("--hint-tool"),
        "run": _with("--hint-tool", base=_RUN),
        "ensure": _with("--hint-tool", base=_ENSURE_DRY),
        "build-gt-cache": _GT,
    },
    "wellington": {
        "plan": _with("--hint-tool"),
        "run": _with("--hint-tool", base=_RUN),
        "ensure": _with("--hint-tool", base=_ENSURE_DRY),
        "build-gt-cache": _GT,
    },
    "dnase2tf": {
        "plan": _with("--hint-tool"),
        "run": _with("--hint-tool", "--step", base=_RUN),
        "ensure": _with("--hint-tool", base=_ENSURE_DRY),
        "build-gt-cache": _GT,
    },
    "neph": {
        "plan": _with("--neph-tool", "--hint-tool"),
        "run": _with("--step", "--force-neph-core", "--neph-tool", "--hint-tool", base=_RUN),
        "ensure": _with("--neph-tool", "--hint-tool", "--force-neph-core", base=_ENSURE_DRY),
    },
    "tobias": {
        "plan": _with("--tobias-tool", "--neph-tool", "--hint-tool"),
        "run": _with("--tobias-tool", "--neph-tool", "--hint-tool", base=_RUN),
        "ensure": _with("--tobias-tool", "--neph-tool", "--hint-tool", base=_ENSURE_DRY),
    },
    "piq": {
        "plan": _with("--piq-tool", "--centipede-tool", "--neph-tool", "--hint-tool"),
        "run": _with("--piq-tool", "--centipede-tool", "--neph-tool", "--hint-tool", base=_RUN),
        "ensure": _with(
            "--piq-tool", "--centipede-tool", "--neph-tool", "--hint-tool",
            base=_ENSURE_DRY,
        ),
    },
    "centipede": {
        "plan": _with("--centipede-tool", "--neph-tool", "--hint-tool"),
        "run": _with("--centipede-tool", "--neph-tool", "--hint-tool", base=_RUN),
        "precompute-fimo": frozenset({"--global-config", "--samples-dir", "--need-tsv"}),
        "ensure": _with("--centipede-tool", "--neph-tool", "--hint-tool", base=_ENSURE_DRY),
    },
    "mscentipede": {
        "plan": _COMMON,
        "run": _RUN,
        "collect": _COMMON,
        "triage": frozenset({
            "--global-config", "--samples-dir", "--sample", "--format", "--no-reconcile",
        }),
        "repair": frozenset({
            "--global-config", "--samples-dir", "--sample", "--dry-run",
            "--no-reconcile", "--max-resubmit", "--max-repair",
        }),
        "ensure": _ENSURE_DRY,
    },
    "bindnase": {
        "plan": _with("--chrom-mode", "--train-cell"),
        "run": _with("--chrom-mode", "--train-cell", base=_RUN),
        "collect": _with("--chrom-mode", "--train-cell"),
        "ensure": _with("--chrom-mode", "--train-cell", base=_ENSURE_CORE),
    },
    "millipede": {
        "plan": _COMMON,
        "run": _RUN,
        "collect": _COMMON,
        "ensure": _ENSURE_CORE,
    },
    "flr": {
        "plan": _COMMON,
        "run": _RUN,
        "collect": _COMMON,
        "ensure": _ENSURE_CORE,
    },
    "footprint_tools": {
        "plan": _with("--hint-tool"),
        "run": _with("--hint-tool", base=_RUN),
        "ensure": _with("--hint-tool", base=_ENSURE_DRY),
        "build-gt-cache": _GT,
    },
    "access_atac": {
        "plan": _with("--hint-tool"),
        "run": _with("--hint-tool", base=_RUN),
        "ensure": _with("--hint-tool", base=_ENSURE_DRY),
        "validate-gate": frozenset({"--global-config"}),
        "build-gt-cache": _GT,
    },
    "chrombpnet": {
        "plan": _with("--hint-tool"),
        "run": _with("--hint-tool", base=_RUN),
        "ensure": _with("--hint-tool", base=_ENSURE_DRY),
        "build-gt-cache": _GT,
    },
    "scprinter": {
        "plan": _with("--hint-tool"),
        "run": _with("--phase", "--hint-tool", base=_RUN),
        "ensure": _with("--hint-tool", base=_ENSURE_DRY),
        "build-gt-cache": _GT,
    },
    "tracebind": {
        "plan": _COMMON,
        "run": _RUN,
        "collect": _COMMON,
        "ensure": _ENSURE_CORE,
    },
    "peaks_fimo": {
        "plan": _COMMON,
        "run": _RUN,
        "collect": _COMMON,
    },
}


def runner_commands(slug: str) -> dict[str, frozenset[str]] | None:
    return RUNNER_OPTIONS.get(slug)


def command_options(slug: str, mode: str) -> frozenset[str] | None:
    commands = RUNNER_OPTIONS.get(slug)
    if not commands:
        return None
    return commands.get(mode)


def repeatable_options(slug: str, mode: str) -> frozenset[str]:
    return REPEATABLE_OPTIONS.get((slug, mode), frozenset())


def option_choices(slug: str, mode: str, option: str) -> tuple[tuple[str, ...], bool | None] | None:
    return OPTION_CHOICES.get((slug, mode, option))


def reject_unknown_choice(slug: str, mode: str, option: str, value: str) -> None:
    """Reject a token outside the Click.Choice recorded for this option."""
    spec = option_choices(slug, mode, option)
    if spec is None:
        return
    choices, case_sensitive = spec
    if case_sensitive is False:
        ok = value.lower() in {item.lower() for item in choices}
    else:
        ok = value in choices
    if not ok:
        shown = ", ".join(choices)
        raise ValueError(
            f"invalid {option} {value!r} for {slug} {mode} (choices: {shown})"
        )


def quote_forwarded_args(
    tokens: list[str] | None,
    allowed: frozenset[str],
    *,
    repeatable: frozenset[str] = frozenset(),
    slug: str = "",
    mode: str = "",
) -> list[str]:
    """Quote extra CLI tokens that this subcommand already defines.

    Short options are rewritten to the long form Click also accepts.
    Flags marked repeatable may occur more than once, once per value.
    """
    if not tokens:
        return []
    out: list[str] = []
    seen: set[str] = set()
    i = 0
    while i < len(tokens):
        raw = str(tokens[i])
        tok = SHORT_OPTIONS.get(raw, raw)
        if not tok.startswith("--") or any(ch in tok for ch in " \t\n;&|$`"):
            raise ValueError(f"rejected pipeline argument: {raw!r}")
        if tok not in allowed:
            raise ValueError(
                f"{tok} is not an argument of this runner subcommand"
            )
        if tok in seen and tok not in repeatable:
            raise ValueError(f"{tok} does not repeat on this runner subcommand")
        seen.add(tok)
        out.append(tok)
        i += 1
        if tok in FLAG_ONLY:
            continue
        if i >= len(tokens) or str(tokens[i]).startswith("-"):
            raise ValueError(f"{tok} requires a value")
        val = str(tokens[i])
        if any(ch in val for ch in "\n;&|$`"):
            raise ValueError(f"rejected value for {tok}")
        if slug and mode:
            reject_unknown_choice(slug, mode, tok, val)
        out.append(shlex.quote(val))
        i += 1
    return out
