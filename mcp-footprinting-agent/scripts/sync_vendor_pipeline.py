#!/usr/bin/env python3
"""Refresh the replaceable half of the vendored pipeline copy.

Reads drivers/_vendor_pipeline/sync_manifest.txt.

  python3 scripts/sync_vendor_pipeline.py           # report drift
  python3 scripts/sync_vendor_pipeline.py --apply   # overwrite `replace` files only

`pin` entries are never written. Destination is drivers/_vendor_pipeline
(mcp_drivers_test is a symlink to drivers/).

Source is the sibling checkout benchmark/pipeline (GitLab tfbs_benchmaking_code).
The absolute source path is written to the site config outside this checkout
(vendor-pipeline.json). SYNC_STAMP.txt keeps the commit only.
"""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

AGENT = Path(__file__).resolve().parents[1]
_REPO_SCRIPTS = AGENT.parent / "scripts"
if str(_REPO_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_REPO_SCRIPTS))
from host_records import write_site_config  # noqa: E402

MANIFEST = AGENT / "drivers" / "_vendor_pipeline" / "sync_manifest.txt"
DEFAULT_PIPELINE = AGENT.parents[1] / "pipeline"
DEST = AGENT / "drivers" / "_vendor_pipeline"


def parse_manifest(path: Path) -> tuple[list[str], list[str]]:
    replace: list[str] = []
    pin: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        kind, rel = line.split(None, 1)
        rel = rel.strip()
        if kind == "replace":
            replace.append(rel)
        elif kind == "pin":
            pin.append(rel)
        else:
            raise SystemExit(f"unknown manifest tag {kind!r} in {path}")
    overlap = set(replace) & set(pin)
    if overlap:
        raise SystemExit(f"listed as both replace and pin: {sorted(overlap)}")
    return replace, pin


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def pipeline_commit(pipeline: Path) -> str:
    try:
        out = subprocess.run(
            ["git", "-C", str(pipeline), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        return f"unknown ({exc})"
    return out.stdout.strip()


def unlisted_py(dest: Path, known: set[str]) -> list[str]:
    found: list[str] = []
    for path in dest.rglob("*.py"):
        rel = path.relative_to(dest).as_posix()
        if rel not in known:
            found.append(rel)
    return sorted(found)


def check(pipeline: Path, replace: list[str], pin: list[str]) -> int:
    known = set(replace) | set(pin)
    drifted: list[str] = []
    print(f"pipeline {pipeline}")
    print(f"commit   {pipeline_commit(pipeline)}")
    print(f"replace  {len(replace)}    pin {len(pin)}")
    for rel in replace:
        src = pipeline / rel
        if not src.is_file():
            print(f"MISSING  {rel}")
            drifted.append(rel)
            continue
        src_hash = sha256(src)
        dest = DEST / rel
        if not dest.is_file():
            print(f"ABSENT   {rel}")
            drifted.append(rel)
        elif sha256(dest) != src_hash:
            print(f"DIFF     {rel}")
            drifted.append(rel)
        else:
            print(f"same     {rel}")
    for rel in pin:
        dest = DEST / rel
        mark = "pin" if dest.is_file() else "PIN MISSING"
        print(f"{mark:8} {rel}")
    for rel in unlisted_py(DEST, known):
        print(f"UNLISTED {rel}")
        drifted.append(rel)
    if drifted:
        print(f"\n{len(set(drifted))} replace path(s) differ or are unlisted. "
              "Re-run with --apply to overwrite the replace set only.")
        return 1
    print("\nreplace set matches the pipeline checkout.")
    return 0


def apply(pipeline: Path, replace: list[str], pin: list[str]) -> int:
    missing = [rel for rel in replace if not (pipeline / rel).is_file()]
    if missing:
        for rel in missing:
            print(f"MISSING  {rel}", file=sys.stderr)
        return 1
    for rel in pin:
        if not (DEST / rel).is_file():
            print(f"PIN MISSING {rel}", file=sys.stderr)
            return 1
    commit = pipeline_commit(pipeline)
    stamped = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for rel in replace:
        dest = DEST / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes((pipeline / rel).read_bytes())
        print(f"copied   {rel}")
    write_site_config(
        "vendor-pipeline.json",
        {"source": str(pipeline), "commit": commit, "applied_at": stamped},
    )
    stamp = DEST / "SYNC_STAMP.txt"
    lines = [
        f"commit: {commit}",
        f"applied_at: {stamped}",
        "replace:",
        *[f"  {rel}" for rel in replace],
        "pin:",
        *[f"  {rel}" for rel in pin],
        "",
    ]
    stamp.write_text("\n".join(lines), encoding="utf-8")
    print(f"stamp    {stamp.relative_to(AGENT)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="overwrite replace-set files from the pipeline checkout",
    )
    parser.add_argument(
        "--pipeline",
        type=Path,
        default=DEFAULT_PIPELINE,
        help=f"pipeline checkout (default: {DEFAULT_PIPELINE})",
    )
    args = parser.parse_args()
    pipeline = args.pipeline.resolve()
    if not MANIFEST.is_file():
        print(f"manifest not found: {MANIFEST}", file=sys.stderr)
        return 1
    if not pipeline.is_dir():
        print(f"pipeline checkout not found: {pipeline}", file=sys.stderr)
        return 1
    replace, pin = parse_manifest(MANIFEST)
    if args.apply:
        return apply(pipeline, replace, pin)
    return check(pipeline, replace, pin)


if __name__ == "__main__":
    raise SystemExit(main())
