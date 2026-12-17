#!/usr/bin/env python3
"""Docker pull with optional JSON progress checkpoint file."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path


def _write_progress(path: Path | None, payload: dict) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload["updated_at"] = time.time()
    path.write_text(json.dumps(payload, indent=2) + "\n")


def pull_image(image: str, pull_ref: str, progress_file: Path | None) -> dict:
    ref = pull_ref or image
    _write_progress(progress_file, {
        "phase": "docker_pull",
        "image": image,
        "pull_ref": ref,
        "status": "in_progress",
        "pct": 0.0,
        "message": f"pulling {ref}",
    })
    proc = subprocess.Popen(
        ["docker", "pull", ref],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    layers_total = 0
    layers_done = 0
    last_pct = 0.0
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.strip()
        if "Pull complete" in line or "Already exists" in line:
            layers_done += 1
            if layers_total > 0:
                last_pct = min(99.0, 100.0 * layers_done / layers_total)
            _write_progress(progress_file, {
                "phase": "docker_pull",
                "image": image,
                "pull_ref": ref,
                "status": "in_progress",
                "pct": last_pct,
                "message": line,
                "layers_done": layers_done,
                "layers_total": layers_total or None,
            })
        m = re.search(r"(\d+)/(\d+)", line)
        if m:
            layers_done = int(m.group(1))
            layers_total = int(m.group(2))
            last_pct = min(99.0, 100.0 * layers_done / max(layers_total, 1))
            _write_progress(progress_file, {
                "phase": "docker_pull",
                "image": image,
                "pull_ref": ref,
                "status": "in_progress",
                "pct": last_pct,
                "message": line,
                "layers_done": layers_done,
                "layers_total": layers_total,
            })
    code = proc.wait()
    ok = code == 0
    if ok and image and ref != image:
        tag = subprocess.run(
            ["docker", "tag", ref, image],
            capture_output=True,
            text=True,
        )
        if tag.returncode != 0:
            ok = False
            code = tag.returncode
    out = {
        "ok": ok,
        "image": image,
        "pull_ref": ref,
        "returncode": code,
        "status": "done" if ok else "failed",
        "pct": 100.0 if ok else last_pct,
    }
    _write_progress(progress_file, {
        "phase": "docker_pull",
        **out,
        "message": "pull complete" if ok else f"pull failed rc={code}",
    })
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Local image name to verify after pull")
    parser.add_argument("--pull-ref", required=True, help="docker pull reference")
    parser.add_argument("--progress-file", type=Path, default=None)
    args = parser.parse_args()
    result = pull_image(args.image, args.pull_ref, args.progress_file)
    print(json.dumps(result))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
