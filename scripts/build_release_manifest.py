#!/usr/bin/env python3
"""Write source and platform release inventories from release/packaging_rules.json.

Paths in the output are relative to this checkout. The script does not install
a runtime, does not rewrite runtime/, and does not read a path outside the
checkout.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES_PATH = ROOT / "release" / "packaging_rules.json"
MANIFEST_DIR = ROOT / "release" / "manifests"
AUDIT_DIR = ROOT / "release" / "audit"

GENERIC_NEEDLES = (
    (b"BEGIN OPENSSH PRIVATE KEY", "private-key"),
    (b"BEGIN RSA PRIVATE KEY", "private-key"),
    (b"BEGIN EC PRIVATE KEY", "private-key"),
    (b"/Users/", "local-home"),
)


def load_needles() -> tuple[tuple[bytes, str], ...]:
    """Site needles stay in release/audit/, which the packaging rules exclude."""
    extra = []
    path = AUDIT_DIR / "scan_needles.txt"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            body = line.split("#", 1)[0].strip()
            if not body or "\t" not in body:
                continue
            needle, kind = body.split("\t", 1)
            if needle:
                extra.append((needle.encode("utf-8"), kind.strip()))
    return GENERIC_NEEDLES + tuple(extra)


def load_rules() -> dict:
    return json.loads(RULES_PATH.read_text(encoding="utf-8"))


def match_rule(rel: str, rule: dict) -> bool:
    name = rel.rsplit("/", 1)[-1]
    if "exact" in rule:
        return rel == rule["exact"]
    if "prefix" in rule:
        return rel.startswith(rule["prefix"])
    if "suffix" in rule:
        return rel.endswith(rule["suffix"])
    if "contains" in rule:
        return rule["contains"] in rel
    if "name" in rule:
        return name == rule["name"]
    if "glob_name" in rule:
        return fnmatch.fnmatch(name, rule["glob_name"])
    raise ValueError(f"exclude rule has no matcher: {rule}")


def first_exclude(rel: str, rules: list[dict]) -> str:
    for rule in rules:
        if match_rule(rel, rule):
            return str(rule["reason"])
    return ""


def runtime_allowed(rel: str, allow: list[str]) -> bool:
    for item in allow:
        if item.endswith("/") and rel.startswith(item):
            return True
        if rel == item or rel.startswith(item):
            return True
    return False


def decide(rel: str, profile: str, rules: dict) -> tuple[bool, str]:
    reason = first_exclude(rel, rules["common_exclude"])
    if reason:
        return False, reason
    if profile == "source":
        reason = first_exclude(rel, rules["source_exclude"])
        if reason:
            return False, reason
        return True, ""
    reason = first_exclude(rel, rules["platform_exclude"])
    if reason:
        return False, reason
    if rel.startswith("runtime/"):
        if runtime_allowed(rel, rules["platform_runtime_allow"]):
            return True, ""
        return False, "outside the darwin-arm64 core runtime"
    return True, ""


def purpose(rel: str) -> str:
    if rel.startswith("runtime/bin/"):
        return "runtime-tool"
    if rel.startswith("runtime/python/"):
        return "python-runtime"
    if rel.startswith("runtime/envs/"):
        return "core-environment"
    if rel.startswith("runtime/"):
        return "runtime-other"
    if rel.startswith("scripts/"):
        return "install-or-launch"
    if rel.startswith("docs/") or rel.endswith("README.md"):
        return "documentation"
    if "requirements" in rel or rel.endswith(".lock") or rel.endswith("uv-pin.txt"):
        return "dependency-pin"
    if rel.startswith("mcp-footprinting-agent/drivers/"):
        return "caller-driver"
    if rel.startswith("mcp-footprinting-agent/config/") or rel.startswith("mcp-footprinting-agent/registry/"):
        return "configuration"
    if rel.startswith("mcp-footprinting-agent/mcp_footprint/") or rel.startswith("mcp-hpc-slurm/"):
        return "server"
    if rel.startswith("demo/"):
        return "optional-demo"
    if rel.startswith("agent/"):
        return "optional-agent-client"
    if rel.startswith(".github/"):
        return "ci"
    if rel == "RELEASE.json" or rel.startswith("release/") or rel.startswith("config/release/") or rel.startswith("config/cursor/"):
        return "release-metadata"
    return "product"


def is_runtime_binary(rel: str) -> bool:
    if not rel.startswith("runtime/"):
        return False
    base = rel.rsplit("/", 1)[-1]
    if base in {"uv", "python", "python3", "python3.12"}:
        return True
    return rel.endswith((".so", ".dylib", ".a"))


def platform_limit(rel: str, included: bool, profile: str) -> str:
    if rel.startswith("runtime/python/") or rel.startswith("runtime/envs/") or rel == "runtime/bin/uv":
        return "darwin-arm64"
    if profile == "platform-darwin-arm64" and included and rel.startswith("runtime/"):
        return "darwin-arm64"
    return ""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def iter_entries():
    for dirpath, dirnames, filenames in os.walk(ROOT):
        held = []
        for name in list(dirnames):
            path = Path(dirpath) / name
            if path.is_symlink():
                held.append(path)
                dirnames.remove(name)
        dirnames.sort()
        for path in held:
            yield path
        for name in sorted(filenames):
            yield Path(dirpath) / name


def rel_of(path: Path) -> str:
    rel = path.relative_to(ROOT).as_posix()
    if rel.startswith("../") or rel == ".." or os.path.isabs(rel):
        raise RuntimeError(f"release path escaped the checkout: {rel}")
    return rel


def entry_for(path: Path, profile: str, rules: dict) -> dict:
    rel = rel_of(path)
    included, reason = decide(rel, profile, rules)
    if path.is_symlink():
        digest = hashlib.sha256(os.readlink(path).encode("utf-8", "surrogateescape")).hexdigest()
        kind = "symlink"
    elif path.is_file():
        digest = sha256_file(path)
        kind = "file"
    else:
        digest = ""
        kind = "other"
    return {
        "release_type": rules["profiles"][profile]["release_type"],
        "path": rel,
        "sha256": digest,
        "kind": kind,
        "purpose": purpose(rel),
        "included": included,
        "exclude_reason": reason,
        "platform_limit": platform_limit(rel, included, profile),
        "contains_runtime_binary": bool(included and is_runtime_binary(rel)),
    }


def _only_runner_home(data: bytes) -> bool:
    """True when every /Users/ prefix is the public GitHub Actions runner path."""
    start = 0
    found = False
    while True:
        index = data.find(b"/Users/", start)
        if index < 0:
            return found
        found = True
        if not data.startswith(b"/Users/runner/", index):
            return False
        start = index + len(b"/Users/")


def allowed_hit(rel: str, kind: str, data: bytes) -> bool:
    if rel.endswith("mcp_footprint/notebook_evidence.py") and kind in {"internal-mount", "local-home", "private-key"}:
        return True
    if rel.endswith("mcp_footprint/runtime_launch.py") and kind == "private-key":
        return True
    if rel == "scripts/build_release_manifest.py" and kind in {"local-home", "private-key"}:
        return True
    if kind == "local-home" and _only_runner_home(data) and (
        rel == "runtime/bin/uv" or "/site-packages/" in rel
    ):
        return True
    if kind == "private-key" and "/site-packages/cryptography/" in rel:
        return True
    return False


def scan(path: Path, rel: str, needles: tuple[tuple[bytes, str], ...]) -> list[dict]:
    if path.is_symlink():
        target = os.readlink(path)
        hits = []
        for needle, kind in needles:
            if needle.decode("utf-8", "ignore") in target:
                if allowed_hit(rel, kind, target.encode("utf-8", "surrogateescape")):
                    continue
                hits.append({"path": rel, "kind": kind, "where": "symlink"})
        if target.startswith("/"):
            hits.append({"path": rel, "kind": "absolute-symlink", "where": "symlink"})
        return hits
    try:
        data = path.read_bytes()
    except OSError:
        return [{"path": rel, "kind": "unreadable", "where": "file"}]
    hits = []
    for needle, kind in needles:
        if needle in data and not allowed_hit(rel, kind, data):
            hits.append({"path": rel, "kind": kind, "where": "file"})
    return hits


def require(path: str) -> None:
    target = ROOT / path
    if not target.is_file():
        raise SystemExit(f"RELEASE.json references a missing file: {path}")


def check_release_json() -> list[str]:
    payload = json.loads((ROOT / "RELEASE.json").read_text(encoding="utf-8"))
    errors = []
    for key in ("source_tree", "source_sha256_manifest", "source_sync_id", "source_sync_mode"):
        if key in payload:
            errors.append(f"RELEASE.json still has {key}")
    for key in ("name", "version", "source_commit", "source_id", "git_required", "python", "uv"):
        if key not in payload:
            errors.append(f"RELEASE.json missing {key}")
    for key in ("runtime_lock", "packaging_rules", "uv_pin"):
        value = str(payload.get(key) or "")
        if not value or value.startswith("/") or value.startswith("~"):
            errors.append(f"RELEASE.json {key} is not a relative path")
            continue
        require(value)
    return errors


def closure(source_rows: list[dict], platform_rows: list[dict], rules: dict) -> dict:
    def included_set(rows: list[dict]) -> set[str]:
        return {row["path"] for row in rows if row["included"]}

    source = included_set(source_rows)
    platform = included_set(platform_rows)
    launcher = "scripts/yeti_runtime_python.sh"
    launcher_text = (ROOT / launcher).read_text(encoding="utf-8")
    source_need = [
        "scripts/setup_mcp_venv.sh",
        "scripts/yeti_runtime_python.sh",
        "scripts/yeti_runtime.py",
        "scripts/run_yeti_mcp.sh",
        "scripts/run_yeti_hpc_mcp.sh",
        "release/uv-pin.txt",
        "release/packaging_rules.json",
        "mcp-footprinting-agent/requirements-runtime-core.lock",
        "mcp-footprinting-agent/mcp_footprint/runtime_resolver.py",
        "mcp-hpc-slurm/server.py",
        "config/cursor/mcp.example.json",
        "config/release/redaction.example.json",
    ]
    source_absent = ["runtime/bin/uv", ".cursor/mcp.json"]
    platform_need = [
        "runtime/bin/uv",
        "runtime/manifest.json",
        "scripts/run_yeti_mcp.sh",
        "scripts/run_yeti_hpc_mcp.sh",
        "mcp-hpc-slurm/server.py",
    ]
    report = {
        "source_missing": [item for item in source_need if item not in source],
        "source_unexpected": [item for item in source_absent if item in source],
        "source_runtime_files": sorted(item for item in source if item.startswith("runtime/")),
        "platform_missing": [item for item in platform_need if item not in platform],
        "platform_has_core_env": any(item.startswith("runtime/envs/core-") for item in platform),
        "platform_has_cpython": any(
            item.startswith("runtime/python/cpython-3.12.13-macos-aarch64-none/") for item in platform
        ),
        "platform_other_python": sorted(
            item for item in platform
            if item.startswith("runtime/python/")
            and "macos-aarch64" not in item
            and item != "runtime/python/cpython-3.12-macos-aarch64-none"
        ),
        "launcher_pins_uv": "release/uv-pin.txt" in launcher_text and "would download" not in launcher_text,
        "launcher_bootstraps": "bootstrap_uv" in launcher_text and "uv-pin.txt" in launcher_text,
        "launcher_refuses_when_uv_missing_without_bootstrap": "Refusing system Python" in launcher_text
        and "bootstrap_uv" not in launcher_text,
        "python": rules["profiles"]["platform-darwin-arm64"]["python"],
        "uv_pin_present": (ROOT / "release" / "uv-pin.txt").is_file(),
    }
    report["source_closed"] = (
        not report["source_missing"]
        and not report["source_unexpected"]
        and not report["source_runtime_files"]
        and report["launcher_bootstraps"]
        and not report["launcher_refuses_when_uv_missing_without_bootstrap"]
    )
    report["platform_files_present"] = (
        not report["platform_missing"]
        and report["platform_has_core_env"]
        and report["platform_has_cpython"]
        and not report["platform_other_python"]
    )
    return report


def write_manifest(profile: str, rows: list[dict], rules: dict) -> None:
    payload = {
        "release_type": rules["profiles"][profile]["release_type"],
        "profile": profile,
        "os": rules["profiles"][profile]["os"],
        "arch": rules["profiles"][profile]["arch"],
        "python": rules["profiles"][profile]["python"],
        "files": rows,
    }
    path = MANIFEST_DIR / f"{profile}.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    rules = load_rules()
    needles = load_needles()
    release_errors = check_release_json()
    profiles = ("source", "platform-darwin-arm64")
    built: dict[str, list[dict]] = {name: [] for name in profiles}
    privacy: dict[str, list[dict]] = {name: [] for name in profiles}
    for path in iter_entries():
        if not path.is_file() and not path.is_symlink():
            continue
        rel = rel_of(path)
        if rel.startswith("release/manifests/"):
            continue
        for profile in profiles:
            row = entry_for(path, profile, rules)
            built[profile].append(row)
            if row["included"]:
                privacy[profile].extend(scan(path, rel, needles))
    MANIFEST_DIR.mkdir(parents=True, exist_ok=True)
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    for profile in profiles:
        built[profile].sort(key=lambda item: item["path"])
        write_manifest(profile, built[profile], rules)
    install = closure(built["source"], built["platform-darwin-arm64"], rules)
    summary = {
        "release_json_errors": release_errors,
        "install_closure": install,
        "profiles": {},
    }
    for profile in profiles:
        rows = built[profile]
        included = [row for row in rows if row["included"]]
        hits = privacy[profile]
        prefix_hits = [hit for hit in hits if hit["kind"] in {"local-home", "local-username", "absolute-symlink"}]
        secret_hits = [hit for hit in hits if hit["kind"] not in {"local-home", "local-username", "absolute-symlink"}]
        if profile == "source":
            status = "READY" if install["source_closed"] and not hits and not release_errors else "NOT READY"
        else:
            status = "NOT READY" if prefix_hits or secret_hits or not install["platform_files_present"] or release_errors else "READY"
        summary["profiles"][profile] = {
            "status": status,
            "included": len(included),
            "excluded": len(rows) - len(included),
            "privacy_hits": len(hits),
            "runtime_binaries": sum(1 for row in included if row["contains_runtime_binary"]),
        }
    (AUDIT_DIR / "privacy_scan.json").write_text(
        json.dumps(privacy, indent=2) + "\n", encoding="utf-8"
    )
    (AUDIT_DIR / "install_closure.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
