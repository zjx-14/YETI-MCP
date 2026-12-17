"""Compare MCP runner forwarding with Click definitions parsed from source.

Importing the runners is not possible here: each module imports the pipeline
package before its Click group exists. The comparison uses the AST of the
decorator list instead.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from .pipeline_benchmark_runner import CALLER_RUNNER_SLUG, build_pipeline_runner_command
from .pipeline_click_ast import ClickCommand, parse_click_file, slug_from_runner_name
from .pipeline_runner_argv import (
    FLAG_ONLY,
    OPTION_CHOICES,
    RUNNER_OPTIONS,
    SHORT_OPTIONS,
    option_choices,
    repeatable_options,
)

FAILURES = frozenset({
    "MISSING IN MCP",
    "INCORRECT TYPE",
    "INCORRECT DEFAULT",
    "INCORRECT MULTIPLICITY",
    "INCORRECT FORWARDING",
})

_PATH_FLAGS = frozenset({"--global-config", "--samples-dir"})
_FLAG_RE = re.compile(r"--[A-Za-z0-9][A-Za-z0-9-]*")


@dataclass(frozen=True)
class Finding:
    slug: str
    command: str
    option: str
    classification: str
    detail: str


def _caller(slug: str) -> str:
    for name, mapped in CALLER_RUNNER_SLUG.items():
        if mapped == slug:
            return name
    raise KeyError(slug)


def load_runners(runners_dir: Path) -> dict[str, list[ClickCommand]]:
    found: dict[str, list[ClickCommand]] = {}
    paths = sorted(runners_dir.glob("run_*_benchmark.py"))
    if not paths:
        raise FileNotFoundError(f"no benchmark runners in {runners_dir}")
    for path in paths:
        slug = slug_from_runner_name(path.name)
        if slug not in RUNNER_OPTIONS:
            continue
        found[slug] = parse_click_file(path)
    missing = sorted(set(RUNNER_OPTIONS) - set(found))
    if missing:
        raise FileNotFoundError(
            "runner source missing for: " + ", ".join(missing)
        )
    return found


def _detail(opt) -> str:
    default = repr(opt.default) if opt.default_set else "unset"
    choices = ",".join(opt.choices) if opt.choices else "-"
    shorts = ",".join(opt.shorts) or "-"
    return (
        f"type={opt.type_name or 'text'} default={default} required={opt.required} "
        f"multiple={opt.multiple} flag={opt.is_flag or opt.flag_pair} "
        f"shorts={shorts} choices={choices} case_sensitive={opt.case_sensitive}"
    )


def classify_runners(runners_dir: Path) -> list[Finding]:
    """One row per original option, plus rows for MCP-only commands or options."""
    rows: list[Finding] = []
    parsed = load_runners(runners_dir)
    seen_shorts: set[str] = set()
    for slug, commands in parsed.items():
        mcp_commands = RUNNER_OPTIONS[slug]
        by_name = {cmd.name: cmd for cmd in commands}
        for name in sorted(set(mcp_commands) - set(by_name)):
            rows.append(Finding(slug, name, "(command)", "INCORRECT FORWARDING", "MCP lists a subcommand the runner source does not define"))
        for name in sorted(set(by_name) - set(mcp_commands)):
            rows.append(Finding(slug, name, "(command)", "MISSING IN MCP", "runner defines a subcommand MCP does not forward"))
        for name, cmd in by_name.items():
            if cmd.positional:
                rows.append(Finding(
                    slug, name, "(positional)", "INCORRECT FORWARDING",
                    "positional arguments are not forwarded: " + ",".join(cmd.positional),
                ))
            mcp_opts = mcp_commands.get(name, frozenset())
            original = cmd.long_names()
            for extra in sorted(mcp_opts - original):
                rows.append(Finding(slug, name, extra, "INCORRECT FORWARDING", "MCP accepts an option the runner does not define"))
            for opt in cmd.options:
                for short in opt.shorts:
                    seen_shorts.add(short)
                    primary = opt.longs[0] if opt.longs else ""
                    if SHORT_OPTIONS.get(short) != primary:
                        rows.append(Finding(
                            slug, name, short, "INCORRECT FORWARDING",
                            f"alias {short} should map to {primary}",
                        ))
                for long in opt.longs:
                    rows.append(_classify_option(slug, name, long, opt, long in mcp_opts))
    for short, long in sorted(SHORT_OPTIONS.items()):
        if short not in seen_shorts:
            rows.append(Finding("*", "*", short, "INCORRECT FORWARDING", f"short alias {short}->{long} is not in the runner sources"))
    return rows


def _classify_option(slug: str, command: str, long: str, opt, present: bool) -> Finding:
    if not present:
        return Finding(slug, command, long, "MISSING IN MCP", _detail(opt))
    is_flag = bool(opt.is_flag or opt.flag_pair)
    if is_flag != (long in FLAG_ONLY):
        return Finding(slug, command, long, "INCORRECT TYPE", "boolean flag handling does not match Click: " + _detail(opt))
    recorded = long in repeatable_options(slug, command)
    if recorded != bool(opt.multiple):
        return Finding(slug, command, long, "INCORRECT MULTIPLICITY", _detail(opt))
    spec = option_choices(slug, command, long)
    if opt.choices:
        if spec is None:
            return Finding(slug, command, long, "MISSING IN MCP", "Click.Choice is not recorded: " + _detail(opt))
        if tuple(spec[0]) != tuple(opt.choices) or spec[1] != opt.case_sensitive:
            return Finding(slug, command, long, "INCORRECT TYPE", "choice set or case_sensitive does not match: " + _detail(opt))
    elif spec is not None:
        return Finding(slug, command, long, "INCORRECT TYPE", "MCP records choices the runner does not declare")
    if long in _PATH_FLAGS:
        return Finding(
            slug, command, long, "INTENTIONAL ADAPTER",
            "MCP always passes the overlay global config or the live/overlay samples directory. "
            "Click's default None resolves those paths inside the checkout. " + _detail(opt),
        )
    if long == "--sample" and not opt.required:
        return Finding(
            slug, command, long, "INTENTIONAL ADAPTER",
            "A benchmark tool is bound to one catalog dataset, so a provided sample is one --sample flag. "
            "sample_name=None omits the flag and leaves Click's default, which selects every sample in the profile. "
            + _detail(opt),
        )
    if long == "--phase" and opt.choices and "caller" in opt.choices:
        return Finding(
            slug, command, long, "INTENTIONAL ADAPTER",
            "An omitted phase is not written, so the Click default stands. "
            "run_evaluate=false rewrites an omitted phase or phase 'all' to 'caller' only because this command lists that choice. "
            + _detail(opt),
        )
    return Finding(slug, command, long, "EXACT MATCH", _detail(opt))


def forwarding_problems(cfg: object, runners_dir: Path) -> list[str]:
    """Build every exposed command and check omission, choices, repeats, and flags."""
    problems: list[str] = []
    for slug, commands in load_runners(runners_dir).items():
        caller = _caller(slug)
        for cmd in commands:
            opts = RUNNER_OPTIONS[slug][cmd.name]
            sample = "K562_DNase" if "--sample" in opts else None
            built = build_pipeline_runner_command(
                cfg, caller=caller, sample_name=sample, samples_dir="/samples",
                global_config="/global.toml", mode=cmd.name,
            )
            present = set(_FLAG_RE.findall(built))
            allowed = {name for name in ("--global-config", "--samples-dir", "--sample") if name in opts and (name != "--sample" or sample)}
            extra = present - allowed
            if extra:
                problems.append(f"{slug} {cmd.name} injected {sorted(extra)} in {built}")
            if "--profile" in built or "--phase" in built or "--dry-run" in built:
                problems.append(f"{slug} {cmd.name} included an optional default: {built}")
            for opt in cmd.options:
                if not opt.choices:
                    continue
                legal = str(opt.choices[0])
                illegal = "___not_a_choice"
                _expect_choice(problems, cfg, caller, slug, cmd.name, opt.longs[0], legal, accept=True)
                _expect_choice(problems, cfg, caller, slug, cmd.name, opt.longs[0], illegal, accept=False)
                folded = legal.swapcase()
                if folded != legal:
                    _expect_choice(
                        problems, cfg, caller, slug, cmd.name, opt.longs[0], folded,
                        accept=opt.case_sensitive is False,
                    )
    repeated = build_pipeline_runner_command(
        cfg, caller="Neph", sample_name=["K562_DNase", "GM12878_DNase"],
        samples_dir="/samples", global_config="/global.toml", mode="ensure",
    )
    if repeated.split().count("--sample") != 2:
        problems.append(f"ensure --sample did not repeat: {repeated}")
    try:
        build_pipeline_runner_command(
            cfg, caller="HINT", sample_name=["K562_DNase", "GM12878_DNase"],
            samples_dir="/samples", global_config="/global.toml", mode="run",
        )
        problems.append("HINT run accepted a repeated --sample")
    except ValueError:
        pass
    flagged = build_pipeline_runner_command(
        cfg, caller="HINT", sample_name="K562_DNase", samples_dir="/samples",
        global_config="/global.toml", mode="ensure", pipeline_args=["--dry-run", "--no-run"],
    )
    if "--dry-run true" in flagged or "--no-run true" in flagged or "--dry-run" not in flagged:
        problems.append(f"boolean flags were not forwarded as bare flags: {flagged}")
    seeded = build_pipeline_runner_command(
        cfg, caller="HINT", sample_name="K562_DNase", samples_dir="/samples",
        global_config="/global.toml", seed=3, downsample_pct=25,
    )
    if "--seed 3" not in seeded or "--down-sampling-pct 25" not in seeded:
        problems.append(f"integer options were not forwarded as single tokens: {seeded}")
    if OPTION_CHOICES.get(("tracebind", "run", "--phase")) is None:
        problems.append("tracebind phase choices missing")
    return problems


def _expect_choice(problems: list[str], cfg: object, caller: str, slug: str, mode: str, option: str, value: str, *, accept: bool) -> None:
    kwargs = dict(
        caller=caller, sample_name="K562_DNase" if option != "--cell-line" else None,
        samples_dir="/samples", global_config="/global.toml", mode=mode,
    )
    if option == "--phase":
        kwargs["phase"] = value
    elif option == "--cell-line":
        kwargs["cell_lines"] = [value]
    else:
        kwargs["pipeline_args"] = [option, value]
        if "--sample" not in (RUNNER_OPTIONS[slug].get(mode) or ()):
            kwargs["sample_name"] = None
    try:
        built = build_pipeline_runner_command(cfg, **kwargs)
    except ValueError:
        if accept:
            problems.append(f"{slug} {mode} rejected legal {option} {value!r}")
        return
    if not accept:
        problems.append(f"{slug} {mode} accepted illegal {option} {value!r}: {built}")
        return
    if f"{option} {value}" not in built and f"{option} {value.lower()}" not in built:
        problems.append(f"{slug} {mode} dropped legal {option} {value!r}: {built}")
