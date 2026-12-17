#!/usr/bin/env python3
"""Download demo archives on a machine that can reach Zenodo.

The execution host tries the URL itself. Run this only after that probe fails
with a relayable error. It records the download time and the estimate taken
from the first sample. Transfer time is added with ``stamp-transfer`` after
the files are copied.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
sys.path.insert(0, str(REPO / "mcp-footprinting-agent"))

from mcp_footprint.download_route import (  # noqa: E402
    DownloadRouteError,
    ROUTE_RELAY,
    fetch_with_timing,
    note_text,
    write_receipt,
)

import yaml  # noqa: E402


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _resources(manifest: Path) -> list[dict]:
    loaded = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    rows = loaded.get("resources") or []
    if not rows:
        raise SystemExit(f"ERROR: {manifest} has no resources")
    return rows


def fetch_command(args: argparse.Namespace) -> int:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    files: dict[str, dict] = {}
    for row in _resources(Path(args.manifest)):
        filename = str(row["filename"])
        dest = out / filename
        print(f"controller download {filename} <- {row['source']}", flush=True)
        try:
            timing = fetch_with_timing(
                str(row["source"]),
                dest,
                int(row["bytes"]),
                log=lambda message: print(message, flush=True),
            )
        except DownloadRouteError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        digest = _sha256(dest)
        if digest != str(row["sha256"]).lower():
            dest.unlink(missing_ok=True)
            print(
                f"ERROR: {filename} sha256 {digest} does not match the manifest. Deleted. Not transferred.",
                file=sys.stderr,
            )
            return 1
        files[filename] = {
            "route": ROUTE_RELAY,
            "reason": args.reason,
            "bytes": timing["bytes"],
            "sha256": digest,
            "source": row["source"],
            "download_seconds": timing["download_seconds"],
            "download_eta_seconds": timing["download_eta_seconds"],
        }
        print(
            f"{filename} download finished in {timing['download_seconds']:.1f}s, "
            f"estimate {timing['download_eta_seconds']:.1f}s",
            flush=True,
        )
    pending = out / "download_route.partial.json"
    pending.write_text(json.dumps({"files": files}, indent=2) + "\n", encoding="utf-8")
    print(f"download record {pending}")
    return 0


def stamp_command(args: argparse.Namespace) -> int:
    partial = json.loads(Path(args.partial).read_text(encoding="utf-8"))
    transfers = json.loads(Path(args.transfers).read_text(encoding="utf-8"))
    files = {}
    for filename, entry in partial["files"].items():
        timing = transfers.get(filename)
        if not isinstance(timing, dict):
            print(f"ERROR: {filename} has no transfer timing", file=sys.stderr)
            return 1
        try:
            transfer_seconds = float(timing["seconds"])
            transfer_eta = float(timing["eta_seconds"])
        except (KeyError, TypeError, ValueError):
            print(f"ERROR: {filename} transfer timing could not be read", file=sys.stderr)
            return 1
        if transfer_seconds < 0 or transfer_eta < 0:
            print(f"ERROR: {filename} transfer timing is negative", file=sys.stderr)
            return 1
        note = note_text(
            filename=filename,
            kind=str(entry.get("reason") or "download_failed"),
            download_seconds=float(entry["download_seconds"]),
            download_eta_seconds=float(entry["download_eta_seconds"]),
            transfer_seconds=transfer_seconds,
            transfer_eta_seconds=transfer_eta,
        )
        files[filename] = {
            **entry,
            "transfer_seconds": round(transfer_seconds, 3),
            "transfer_eta_seconds": round(transfer_eta, 3),
            "note": note,
        }
        print(note, flush=True)
    write_receipt(Path(args.out), files)
    print(f"transfer record {args.out}")
    return 0


def direct_command(args: argparse.Namespace) -> int:
    from mcp_footprint.demo_packages import install_demo_package

    root = Path(args.demo_root)
    names = ("mini_reference", "bulk", "scatac", "bmmc", "fimo_chr19")
    for name in names:
        result = install_demo_package(name, demo_root=root)
        print(result.get("note") or result.get("error") or result, flush=True)
        if not result.get("ok"):
            return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    fetch = sub.add_parser("fetch")
    fetch.add_argument("--manifest", required=True)
    fetch.add_argument("--out", required=True)
    fetch.add_argument("--reason", default="zenodo_network_block")
    fetch.set_defaults(func=fetch_command)
    stamp = sub.add_parser("stamp-transfer")
    stamp.add_argument("--partial", required=True)
    stamp.add_argument("--transfers", required=True)
    stamp.add_argument("--out", required=True)
    stamp.set_defaults(func=stamp_command)
    direct = sub.add_parser("direct")
    direct.add_argument("--demo-root", required=True)
    direct.set_defaults(func=direct_command)
    args = parser.parse_args()
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
