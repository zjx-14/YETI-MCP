#!/usr/bin/env python3
"""Copy benchmark/pipeline into vendor/benchmark_pipeline (source-only).

The MCP agent ships this tree so prep can run without GitLab. GitLab remains the
team upstream for updates — re-run this script after pulling pipeline, then commit
or sync to the execution host via sync_bundled_pipeline().

  python3 scripts/sync_bundled_pipeline.py           # dry-run stats
  python3 scripts/sync_bundled_pipeline.py --apply   # write vendor/benchmark_pipeline

Source discovery (first match):
  --pipeline PATH, env BENCHMARK_PIPELINE_ROOT, ../../../pipeline (monorepo layout).
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

AGENT = Path(__file__).resolve().parents[1]
DEST = AGENT / "vendor" / "benchmark_pipeline"
EXCLUDES = Path(__file__).with_name("bundled_pipeline_excludes.txt")
MARKERS = (
    "runners/run_hint_benchmark.py",
    "pipelines/benchmark_prep_chain.py",
    "config.global.toml",
)


def discover_pipeline(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    env = __import__("os").environ.get("BENCHMARK_PIPELINE_ROOT", "").strip()
    if env:
        return Path(env).resolve()
    for base in (AGENT.parents[3], AGENT.parents[2], AGENT.parents[1]):
        cand = (base / "pipeline").resolve()
        if (cand / "runners").is_dir():
            return cand
    return (AGENT.parents[3] / "pipeline").resolve()


def pipeline_commit(pipeline: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(pipeline), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
        return out.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _prune_heavy_dirs(dest: Path) -> None:
    import shutil

    for rel in ("vendor", "tmp_scripts", "logs", "pipelines/scprinter/offline_wheels"):
        path = dest / rel
        if path.exists():
            shutil.rmtree(path)


def rsync_apply(src: Path, dest: Path) -> int:
    dest.mkdir(parents=True, exist_ok=True)
    argv = [
        "rsync",
        "-a",
        "--delete",
        "--delete-excluded",
        "--exclude",
        "vendor/",
        "--exclude",
        "pipelines/scprinter/offline_wheels/",
        "--exclude",
        "tmp_scripts/",
        f"--exclude-from={EXCLUDES}",
        f"{src.as_posix()}/",
        f"{dest.as_posix()}/",
    ]
    proc = subprocess.run(argv)
    if proc.returncode == 0:
        _prune_heavy_dirs(dest)
    return proc.returncode


def rsync_dry_run(src: Path) -> int:
    argv = [
        "rsync",
        "-an",
        "--stats",
        f"--exclude-from={EXCLUDES}",
        f"{src.as_posix()}/",
        f"{DEST.as_posix()}/",
    ]
    return subprocess.run(argv).returncode


def write_stamp(src: Path, commit: str) -> None:
    stamp = DEST / "BUNDLED_SYNC_STAMP.txt"
    lines = [
        f"source: {src}",
        f"commit: {commit}",
        f"applied_at: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}",
        f"excludes: {EXCLUDES.name}",
        "",
    ]
    stamp.write_text("\n".join(lines), encoding="utf-8")


def verify_tree() -> list[str]:
    missing = [rel for rel in MARKERS if not (DEST / rel).is_file()]
    return missing


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--pipeline", type=Path, default=None)
    args = parser.parse_args()
    src = discover_pipeline(args.pipeline)
    if not src.is_dir():
        print(f"pipeline not found: {src}", file=sys.stderr)
        return 1
    if not EXCLUDES.is_file():
        print(f"missing excludes file: {EXCLUDES}", file=sys.stderr)
        return 1
    print(f"source  {src}")
    print(f"commit  {pipeline_commit(src)}")
    print(f"dest    {DEST}")
    if not args.apply:
        return rsync_dry_run(src)
    code = rsync_apply(src, DEST)
    if code != 0:
        return code
    missing = verify_tree()
    if missing:
        for rel in missing:
            print(f"MISSING marker {rel}", file=sys.stderr)
        return 1
    write_stamp(src, pipeline_commit(src))
    digest = hashlib.sha256(DEST.joinpath("pipelines/benchmark_prep_chain.py").read_bytes()).hexdigest()[:12]
    print(f"ok      bundled prep_chain sha256[:12]={digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
