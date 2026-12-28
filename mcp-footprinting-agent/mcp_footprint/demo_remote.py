"""Unpack demo archives on the execution host.

The login node downloads into ``{runs_root}/_demo_cache`` and extracts into
``{runs_root}/demo``. Compute nodes read that shared workdir. If that download
fails, the controller saves the archive under ``~/.cache/yeti-mcp/demo`` and
copies it to the execution host. The checkout is not a download directory.
"""

from __future__ import annotations

import json
import shlex
import time
from pathlib import Path
from typing import Any

_FIMO = (
    ("CTCF", "MA0139.2"),
    ("CEBPB", "MA0466.4"),
    ("BCL11A", "MA2324.1"),
)

_READY_PY = r"""
import json, os, sys
spec = json.loads(sys.stdin.read())
out = {}
for row in spec["checks"]:
    dest = row["destination"]
    kind = row["package"]
    ok = False
    try:
        if kind == "mini_reference":
            manifest = json.load(open(os.path.join(dest, "manifest.json"), encoding="utf-8"))
            ok = manifest.get("mini_reference_version") == row["version"] and all(
                os.path.isfile(os.path.join(dest, name))
                for name in ("genome.fa", "genome.fa.fai", "genome.sizes")
            )
        elif kind == "bulk":
            manifest = json.load(open(os.path.join(dest, "manifest.json"), encoding="utf-8"))
            ref = json.load(open(os.path.join(row["reference"], "manifest.json"), encoding="utf-8"))
            names = os.listdir(dest)
            bams = [n for n in names if n.endswith(".bam")]
            peaks = [n for n in names if n.endswith(".narrowPeak") or n.endswith(".bed")]
            region = manifest.get("region") or {}
            ref_region = ref["regions"][0]
            ok = (
                manifest.get("dataset_version") == row["version"]
                and len(bams) == 1 and bool(peaks)
                and region.get("chrom") == ref_region.get("chrom")
                and region.get("start_0based") == ref_region.get("start_0based")
            )
        elif kind == "fimo_chr19":
            ok = all(
                os.path.isfile(os.path.join(dest, name, acc, "fimo.tsv"))
                for name, acc in row["fimo"]
            )
        else:
            ok = os.path.isfile(os.path.join(dest, "manifest.json"))
    except Exception:
        ok = False
    out[kind] = bool(ok)
print(json.dumps(out))
"""

_EXTRACT_PY = r"""
import hashlib, json, os, shutil, sys, tarfile
archive, dest, top, how, staging, kind, version, reference = sys.argv[1:9]
if os.path.getsize(archive) > 800 * 1024 * 1024:
    sys.exit("archive is larger than 800 MiB")
if os.path.isdir(staging):
    shutil.rmtree(staging)
os.makedirs(staging, exist_ok=True)
root = os.path.realpath(staging)
with tarfile.open(archive, "r:*") as tar:
    for member in tar.getmembers():
        name = member.name
        if name.startswith("/") or ".." in name.split("/"):
            sys.exit("unsafe archive member: " + name)
        target = os.path.realpath(os.path.join(root, name))
        if target != root and not target.startswith(root + os.sep):
            sys.exit("unsafe archive member: " + name)
        if member.issym() or member.islnk():
            sys.exit("archive member is a link: " + name)
    tar.extractall(root)
extracted = os.path.join(staging, top)
if not os.path.isdir(extracted):
    sys.exit(os.path.basename(archive) + " does not contain " + top + "/")
if how == "place":
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    elif os.path.exists(dest):
        os.remove(dest)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.move(extracted, dest)
else:
    os.makedirs(dest, exist_ok=True)
    for child in os.listdir(extracted):
        src = os.path.join(extracted, child)
        target = os.path.join(dest, child)
        if os.path.isdir(target):
            shutil.rmtree(target)
        elif os.path.exists(target):
            os.remove(target)
        shutil.move(src, target)
shutil.rmtree(staging, ignore_errors=True)

def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()

def check_manifest_files():
    manifest = json.load(open(os.path.join(dest, "manifest.json"), encoding="utf-8"))
    for item in manifest.get("files") or []:
        path = os.path.join(dest, str(item["path"]))
        if not os.path.isfile(path):
            sys.exit("missing packaged file " + path)
        if sha256_file(path) != item["sha256"]:
            sys.exit("checksum mismatch for " + path)
    return manifest

if kind == "mini_reference":
    manifest = check_manifest_files()
    for name in ("genome.fa", "genome.fa.fai", "genome.sizes"):
        if not os.path.isfile(os.path.join(dest, name)):
            sys.exit("Mini Reference is missing " + name)
    if manifest.get("mini_reference_version") != version:
        sys.exit("Mini Reference version does not match the demo manifest")
    motifs = os.path.join(dest, "motifs")
    os.makedirs(motifs, exist_ok=True)
    tf_list = os.path.join(motifs, "tf_list.txt")
    transfac = os.path.join(motifs, "jaspar2026_tf3.transfac")
    if not os.path.isfile(tf_list) or os.path.getsize(tf_list) == 0:
        open(tf_list, "w", encoding="utf-8").write("CTCF\nCEBPB\nBCL11A\n")
    if not os.path.isfile(transfac) or os.path.getsize(transfac) == 0:
        open(transfac, "w", encoding="utf-8").write(
            "ID CTCF\nAC MA0139.2\n//\nID CEBPB\nAC MA0466.4\n//\nID BCL11A\nAC MA2324.1\n//\n"
        )
elif kind == "bulk":
    manifest = check_manifest_files()
    names = os.listdir(dest)
    bams = [n for n in names if n.endswith(".bam")]
    peaks = [n for n in names if n.endswith(".narrowPeak") or n.endswith(".bed")]
    if len(bams) != 1:
        sys.exit("expected one BAM in the dataset, found %s" % len(bams))
    if not peaks:
        sys.exit("dataset has no narrowPeak file")
    ref = json.load(open(os.path.join(reference, "manifest.json"), encoding="utf-8"))
    region = manifest.get("region") or {}
    ref_region = ref["regions"][0]
    if region.get("chrom") != ref_region.get("chrom"):
        sys.exit("dataset chromosome does not match the Mini Reference")
    if region.get("start_0based") != ref_region.get("start_0based"):
        sys.exit("dataset window does not match the Mini Reference")
elif kind == "fimo_chr19":
    if not all(os.path.isfile(os.path.join(dest, name, acc, "fimo.tsv")) for name, acc in (
        ("CTCF", "MA0139.2"), ("CEBPB", "MA0466.4"), ("BCL11A", "MA2324.1")
    )):
        sys.exit("fimo archive did not produce " + dest)
elif not os.path.isfile(os.path.join(dest, "manifest.json")):
    sys.exit("archive did not produce " + dest)
print(json.dumps({"bytes": os.path.getsize(archive), "destination": dest}))
"""


def execution_binding() -> tuple[Any, str] | None:
    """SSH executor and workdir. None when this process is the execution host."""
    try:
        from .config import load_config
        from .executor import Executor
    except Exception:
        return None
    try:
        cfg = load_config()
        from .execution_session import restore_execution_session

        restore_execution_session(cfg)
    except Exception:
        return None
    if getattr(cfg.execution, "mode", "") != "ssh":
        return None
    root = str(cfg.runs_root or "").rstrip("/")
    if not root.startswith("/"):
        return None
    return Executor(cfg.execution), root


def remote_demo_layout(runs_root: str, package: str, resource: dict[str, Any]) -> dict[str, str]:
    """Archive and unpacked tree for one package, both under the workdir."""
    root = str(runs_root).rstrip("/")
    demo = f"{root}/demo"
    if package == "mini_reference":
        dest, top, how = f"{demo}/reference", "mini_reference", "place"
    elif package == "bulk":
        dest, top, how = f"{demo}/data", "dataset", "merge"
    else:
        rel = str(resource.get("extract_to") or "").strip("/")
        dest, top, how = f"{demo}/{rel}", str(resource.get("top_name") or ""), "place"
    return {
        "demo": demo,
        "archive": f"{root}/_demo_cache/{resource['filename']}",
        "destination": dest,
        "top_name": top,
        "how": how,
    }


def ready_map(ex: Any, runs_root: str, rows: dict[str, dict[str, Any]]) -> dict[str, bool]:
    reference = remote_demo_layout(runs_root, "mini_reference", rows["mini_reference"])["destination"]
    checks = []
    for package, resource in rows.items():
        layout = remote_demo_layout(runs_root, package, resource)
        checks.append({
            "package": package,
            "version": resource.get("version"),
            "destination": layout["destination"],
            "reference": reference,
            "fimo": [list(pair) for pair in _FIMO],
        })
    payload = json.dumps({"checks": checks})
    # The check used to read stdin. ``bash -lc`` on the login node consumes that
    # stream, so every package came back not ready after a successful extract.
    script = _READY_PY.replace(
        "spec = json.loads(sys.stdin.read())",
        "spec = json.loads(" + json.dumps(payload) + ")",
        1,
    )
    cmd = "python3 - <<'PY'\n" + script + "\nPY"
    result = ex.run(cmd, timeout=120, effect=False)
    empty = {package: False for package in rows}
    if not result.ok:
        return empty
    try:
        parsed = json.loads((result.stdout or "").strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return empty
    return {package: bool(parsed.get(package)) for package in rows}


def present_inputs(ex: Any, directory: str, *patterns: str) -> dict[str, Any]:
    found: dict[str, list[str]] = {}
    for pattern in patterns:
        cmd = (
            f"find {shlex.quote(directory)} -maxdepth 1 -type f "
            f"-name {shlex.quote(pattern)} 2>/dev/null"
        )
        result = ex.run(cmd, timeout=60, effect=False)
        found[pattern] = [line for line in (result.stdout or "").splitlines() if line]
    return {
        "directory": directory,
        "ready": any(found.values()),
        "files": found,
    }


def stopped_package_error(package: str, observed: dict[str, Any]) -> str | None:
    """A finished non-zero install is an error. A live process is not relaunched."""
    if observed.get("alive"):
        return None
    code = observed.get("exit_code")
    if code in (None, 0):
        return None
    tail = str(observed.get("log_tail") or "").strip()
    detail = f"{package} stopped with exit {code}."
    if tail:
        detail = f"{detail} {tail}"
    return detail


def package_chain_script(items: list[dict[str, Any]]) -> str:
    """Install the remaining packages in order. The first failure stops the script."""
    from .net_proxy import system_proxy_shell

    if not items:
        return "exit 0\n"
    q = shlex.quote
    extractor = str(items[0]["extractor"])
    lines = [
        system_proxy_shell(),
        "set -e\n",
        "current_exit=\n",
        "trap 'status=$?; if [ -n \"$current_exit\" ]; then echo $status > \"$current_exit\"; fi' EXIT\n",
        f"cat > {q(extractor)} << 'PY'\n{_EXTRACT_PY}\nPY\n",
    ]
    for item in items:
        archive = str(item["archive"])
        part = archive + ".part"
        pid = archive + ".install.pid"
        exit_path = archive + ".install.exit"
        expected = str(item["sha256"]).lower()
        url = str(item["url"])
        args = " ".join(q(str(arg)) for arg in (
            archive,
            item["destination"],
            item["top_name"],
            item["how"],
            str(item["destination"]) + ".extract",
            item["package"],
            item.get("version") or "",
            item["reference"],
        ))
        lines.append(
            f"current_exit={q(exit_path)}\n"
            f"echo $$ > {q(pid)}\n"
            f"rm -f {q(exit_path)}\n"
            "ready=0\n"
            f"if [ -f {q(archive)} ]; then\n"
            f"  got=$(sha256sum {q(archive)} | awk '{{print $1}}')\n"
            f"  if [ \"$got\" = {q(expected)} ]; then ready=1; fi\n"
            "fi\n"
            "if [ \"$ready\" != 1 ]; then\n"
            f"{resume_curl_shell(q(part), q(url))}"
            f"  mv -f {q(part)} {q(archive)}\n"
            f"  got=$(sha256sum {q(archive)} | awk '{{print $1}}')\n"
            f"  test \"$got\" = {q(expected)}\n"
            "fi\n"
            f"python3 {q(extractor)} {args}\n"
            f"echo 0 > {q(exit_path)}\n"
            f"rm -f {q(pid)}\n"
        )
    lines.append("current_exit=\ntrap - EXIT\n")
    return "".join(lines)


def _chain_items(runs_root: str, packages: list[str], resources: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    parent = f"{str(runs_root).rstrip('/')}/_demo_cache"
    extractor = f"{parent}/yeti-demo-packages.extract.py"
    items = []
    for package in packages:
        resource = resources[package]
        layout = remote_demo_layout(runs_root, package, resource)
        items.append({
            "package": package,
            "archive": layout["archive"],
            "destination": layout["destination"],
            "top_name": layout["top_name"],
            "how": layout["how"],
            "reference": f"{layout['demo']}/reference",
            "sha256": resource["sha256"],
            "url": resource["source"],
            "version": str(resource.get("version") or ""),
            "extractor": extractor,
        })
    return items


def launch_package_chain(ex: Any, runs_root: str, items: list[dict[str, Any]]) -> Any:
    """Start one background job for the remaining packages. A live job is not started again."""
    parent = f"{str(runs_root).rstrip('/')}/_demo_cache"
    script = f"{parent}/yeti-demo-packages.install.sh"
    log = f"{parent}/yeti-demo-packages.install.log"
    q = shlex.quote
    body = package_chain_script(items)
    guards = " || ".join(
        f'(test -f {q(item["archive"] + ".install.pid")} && kill -0 "$(cat {q(item["archive"] + ".install.pid")})" 2>/dev/null)'
        for item in items
    )
    command = (
        f"mkdir -p {q(parent)}; "
        f"if {guards}; then echo installing; exit 0; fi; "
        f"cat > {q(script)} << 'END'\n{body}END\n"
        f"setsid nohup bash {q(script)} </dev/null >{q(log)} 2>&1 & "
        f"echo installing; exit 0"
    )
    return ex.run(command, timeout=60)


def prepare_packages_on_host(
    ex: Any,
    runs_root: str,
    scenario: str,
    packages: list[str],
    demo_root: Path,
    compute: dict[str, Any],
) -> dict[str, Any]:
    """Download the scenario packages that are not unpacked, in plan order.

    One background job continues from the first missing package through the
    last. A package that already failed is returned as that error and is not
    started again.
    """
    from .demo_packages import _MANIFEST_NAME, _resource_rows, load_demo_manifest, scenario_defaults

    manifest = load_demo_manifest(demo_root)
    resources = {
        name: _resource_rows(manifest)[_MANIFEST_NAME[name]]
        for name in packages
    }
    ready = ready_map(ex, runs_root, resources)
    missing = [name for name in packages if not ready.get(name)]
    defaults = scenario_defaults(scenario, demo_root)
    if not missing:
        return {
            "ok": True,
            "in_progress": False,
            "scenario": scenario,
            "packages": list(packages),
            "defaults": defaults,
            "compute": compute,
            "stages": [
                {"ok": True, "package": name, "reused": True}
                for name in packages
            ],
            "ready": {name: True for name in packages},
            "demo_root": f"{str(runs_root).rstrip('/')}/demo",
            "next": (
                "These packages are already unpacked. They are complete in the plan. "
                "Continue the remaining plan steps through the report."
            ),
        }
    probed = probe_install_files(ex, runs_root, resources)
    if not probed.get("ok"):
        return {
            "ok": False,
            "scenario": scenario,
            "packages": list(packages),
            "error": probed.get("error") or "install progress probe failed",
        }
    observed = {
        str(row.get("package")): row
        for row in probed.get("packages") or []
        if isinstance(row, dict)
    }
    active = ""
    for name in missing:
        row = observed.get(name) or {}
        if row.get("alive"):
            active = name
            break
        failed = stopped_package_error(name, row)
        if failed:
            return {
                "ok": False,
                "scenario": scenario,
                "packages": list(packages),
                "package": name,
                "error": failed,
            }
    if not active:
        items = _chain_items(runs_root, missing, resources)
        launched = launch_package_chain(ex, runs_root, items)
        if not launched.ok:
            detail = (launched.stderr or launched.stdout or "the package chain did not start").strip()
            return {
                "ok": False,
                "scenario": scenario,
                "packages": list(packages),
                "package": missing[0],
                "error": detail,
            }
        active = missing[0]
    return {
        "ok": True,
        "in_progress": True,
        "scenario": scenario,
        "packages": list(packages),
        "defaults": defaults,
        "compute": compute,
        "package": active,
        "summary": f"{active} is downloading on the execution host",
        "next": (
            "One background job continues through the remaining packages in order. "
            "Do not start a second download. The confirmed plan continues when this step finishes. "
            "A failure stops the run with that package's exit code and log line."
        ),
    }


def resume_curl_shell(part: str, url: str) -> str:
    """Keep the partial file and continue it after a dropped connection.

    ``part`` and ``url`` are already shell-quoted. Eight attempts cover a
    mid-transfer TLS close. ``curl --retry`` does not retry that error.
    """
    return (
        "attempt=1\n"
        "while [ \"$attempt\" -le 8 ]; do\n"
        f"  if curl -fSL --connect-timeout 20 --retry 3 -C - -A yeti-mcp-demo -o {part} {url}; then\n"
        "    break\n"
        "  fi\n"
        "  attempt=$((attempt+1))\n"
        "  sleep 5\n"
        "done\n"
        "test \"$attempt\" -le 8\n"
    )


def _launch_remote_install(
    ex: Any,
    resource: dict[str, Any],
    package: str,
    layout: dict[str, str],
) -> Any:
    """Start download and unpack on the execution host and return immediately.

    The SSH command exits after ``setsid`` starts the job. The archive keeps
    downloading after this call, and after the MCP process, has gone.
    """
    from .net_proxy import system_proxy_shell

    archive = layout["archive"]
    parent = str(Path(archive).parent)
    state = archive + ".install"
    pid = state + ".pid"
    rc_path = state + ".exit"
    log = state + ".log"
    script = state + ".sh"
    extractor = state + ".py"
    expected = str(resource["sha256"]).lower()
    part = archive + ".part"
    q = shlex.quote
    reference = f"{layout['demo']}/reference"
    args = " ".join(q(arg) for arg in (
        archive,
        layout["destination"],
        layout["top_name"],
        layout["how"],
        layout["destination"] + ".extract",
        package,
        str(resource.get("version") or ""),
        reference,
    ))
    body = system_proxy_shell() + (
        "set -e\n"
        f"trap 'echo $? > {q(rc_path)}' EXIT\n"
        f"mkdir -p {q(parent)}\n"
        f"ready=0\n"
        f"if [ -f {q(archive)} ]; then\n"
        f"  got=$(sha256sum {q(archive)} | awk '{{print $1}}')\n"
        f"  if [ \"$got\" = {q(expected)} ]; then ready=1; fi\n"
        "fi\n"
        "if [ \"$ready\" != 1 ]; then\n"
        f"{resume_curl_shell(q(part), q(str(resource['source'])))}"
        f"  mv -f {q(part)} {q(archive)}\n"
        f"  got=$(sha256sum {q(archive)} | awk '{{print $1}}')\n"
        f"  test \"$got\" = {q(expected)}\n"
        "fi\n"
        f"python3 {q(extractor)} {args}\n"
        f"echo 0 > {q(rc_path)}\n"
    )
    command = (
        f"mkdir -p {q(parent)}; "
        f"if test -f {q(pid)} && kill -0 \"$(cat {q(pid)})\" 2>/dev/null; then "
        f"echo installing; exit 0; fi; "
        f"rm -f {q(rc_path)}; "
        f"cat > {q(extractor)} << 'PY'\n{_EXTRACT_PY}\nPY\n"
        f"cat > {q(script)} << 'END'\n{body}END\n"
        f"setsid nohup bash {q(script)} </dev/null >{q(log)} 2>&1 & "
        f"echo $! > {q(pid)}; "
        f"echo installing; exit 0"
    )
    return ex.run(command, timeout=60)


def _extract(ex: Any, resource: dict[str, Any], package: str, layout: dict[str, str]) -> dict[str, Any]:
    from .demo_packages import DemoPackageError

    reference = f"{layout['demo']}/reference"
    args = [
        layout["archive"],
        layout["destination"],
        layout["top_name"],
        layout["how"],
        layout["destination"] + ".extract",
        package,
        str(resource.get("version") or ""),
        reference,
    ]
    cmd = "python3 - " + " ".join(shlex.quote(arg) for arg in args) + f" <<'PY'\n{_EXTRACT_PY}\nPY"
    result = ex.run(cmd, timeout=3600)
    if not result.ok:
        detail = (result.stderr or result.stdout or "remote extract failed").strip()
        raise DemoPackageError(detail)
    try:
        return json.loads((result.stdout or "").strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError) as exc:
        raise DemoPackageError("unpacking on the execution host returned no result") from exc


def install_on_execution_host(
    ex: Any,
    runs_root: str,
    package: str,
    resource: dict[str, Any],
    demo_root: Path,
    *,
    force: bool,
) -> dict[str, Any]:
    """Download on the login node and unpack under the workdir."""
    from .demo_packages import DemoPackageError, _download_archive, load_demo_manifest

    layout = remote_demo_layout(runs_root, package, resource)
    manifest = load_demo_manifest(demo_root)
    by_name = {
        str(row["name"]): row
        for row in (manifest.get("resources") or [])
        if isinstance(row, dict) and row.get("name")
    }
    from .demo_packages import PACKAGE_NAMES, _MANIFEST_NAME

    rows = {name: by_name[_MANIFEST_NAME[name]] for name in PACKAGE_NAMES}
    started = time.perf_counter()
    if not force and ready_map(ex, runs_root, rows).get(package, False):
        return {
            "ok": True,
            "package": package,
            "reused": True,
            "demo_root": layout["demo"],
            "bytes": int(resource["bytes"]),
            "sha256": resource["sha256"],
            "source": resource["source"],
            "seconds": round(time.perf_counter() - started, 3),
            "route": "login_node",
            "note": f"{resource['filename']}: already unpacked on the execution host; not downloaded again.",
            "download_seconds": 0.0,
            "download_eta_seconds": 0.0,
            "transfer_seconds": 0.0,
            "transfer_eta_seconds": 0.0,
            "extract_to": layout["destination"],
        }
    launched = _launch_remote_install(ex, resource, package, layout)
    lines = [line.strip() for line in (launched.stdout or "").splitlines() if line.strip()]
    if launched.ok and lines and lines[-1] == "installing":
        return {
            "ok": True,
            "in_progress": True,
            "package": package,
            "reused": False,
            "demo_root": layout["demo"],
            "bytes": int(resource["bytes"]),
            "sha256": resource["sha256"],
            "source": resource["source"],
            "seconds": round(time.perf_counter() - started, 3),
            "route": "login_node",
            "note": (
                f"{resource['filename']}: download and unpack continue on the execution host "
                "after this call returns."
            ),
            "summary": f"{package} is downloading on the execution host",
            "download_seconds": 0.0,
            "download_eta_seconds": 0.0,
            "transfer_seconds": 0.0,
            "transfer_eta_seconds": 0.0,
            "extract_to": layout["destination"],
        }
    staged = None
    route = "login_node"
    note = f"{resource['filename']}: downloaded on the login node and unpacked on the execution host."
    transfer = 0.0
    if staged is None:
        from .demo_packages import writable_demo_root

        state = writable_demo_root(demo_root, create=True)
        cache = state / "download-cache"
        cache.mkdir(parents=True, exist_ok=True)
        fetched = _download_archive(state, resource, cache)
        sent = ex.send_file(str(fetched["path"]), layout["archive"], timeout=3600)
        if not sent.ok:
            raise DemoPackageError(
                f"the login-node download failed, and the local file was not copied to the execution host: {(sent.stderr or '')}"
            )
        route = "controller_then_login"
        note = f"{resource['filename']}: the login-node download failed; downloaded locally, copied to the execution host, then unpacked."
        transfer = float(fetched.get("transfer_seconds") or 0.0)
    elif staged == "reused":
        note = f"{resource['filename']}: the execution host already has a package that passed the checksum; unpacked in place."
    parsed = _extract(ex, resource, package, layout)
    return {
        "ok": True,
        "package": package,
        "reused": False,
        "anonymous_download": True,
        "demo_root": layout["demo"],
        "bytes": int(parsed.get("bytes") or resource["bytes"]),
        "sha256": resource["sha256"],
        "source": resource["source"],
        "seconds": round(time.perf_counter() - started, 3),
        "route": route,
        "note": note,
        "download_seconds": 0.0,
        "download_eta_seconds": 0.0,
        "transfer_seconds": transfer,
        "transfer_eta_seconds": 0.0,
        "extract_to": layout["destination"],
    }


_PROGRESS_PY = r"""
import json, os, time
spec = json.loads(sys.stdin.read())
now = time.time()

def size(path):
    try:
        return os.path.getsize(path) if os.path.isfile(path) else 0
    except OSError:
        return 0

def mtime(path):
    try:
        return os.path.getmtime(path) if os.path.isfile(path) else None
    except OSError:
        return None

def cmdline(pid):
    try:
        raw = open("/proc/%d/cmdline" % pid, "rb").read()
    except OSError:
        return ""
    return raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()

def running_tool(pid):
    if not pid:
        return ""
    commands = [cmdline(pid)]
    if os.path.isdir("/proc"):
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                text = open("/proc/%s/status" % name, encoding="utf-8").read()
            except OSError:
                continue
            ppid = None
            for line in text.splitlines():
                if line.startswith("PPid:"):
                    try:
                        ppid = int(line.split()[1])
                    except (IndexError, ValueError):
                        ppid = None
                    break
            if ppid == pid:
                commands.append(cmdline(int(name)))
    blob = " ".join(commands).lower()
    if "curl " in (" " + blob) or blob.startswith("curl"):
        return "curl"
    if "python" in blob:
        return "python"
    head = commands[0].split(" ", 1)[0] if commands and commands[0] else ""
    return os.path.basename(head) if head else ""

out = []
for row in spec["checks"]:
    pid = None
    alive = False
    if os.path.isfile(row["pid"]):
        try:
            pid = int(open(row["pid"], encoding="utf-8").read().strip())
            os.kill(pid, 0)
            alive = True
        except (OSError, ValueError):
            alive = False
    exit_code = None
    if os.path.isfile(row["exit"]):
        raw = open(row["exit"], encoding="utf-8").read().strip()
        try:
            exit_code = int(raw)
        except ValueError:
            exit_code = None
    tail = ""
    log = row["log"]
    if os.path.isfile(log):
        try:
            with open(log, "rb") as handle:
                handle.seek(0, 2)
                handle.seek(max(0, handle.tell() - 2000))
                text = handle.read().decode("utf-8", "replace").replace("\r", "\n")
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            tail = lines[-1] if lines else ""
        except OSError:
            tail = ""
    destination = row.get("destination") or ""
    out.append({
        "package": row["package"],
        "part_bytes": size(row["part"]),
        "archive_bytes": size(row["archive"]),
        "part_path": row["part"],
        "archive_path": row["archive"],
        "destination": destination,
        "destination_exists": bool(destination) and os.path.isdir(destination),
        "pid": pid,
        "alive": alive,
        "command": running_tool(pid) if alive else "",
        "exit_code": exit_code,
        "started_at": mtime(row["pid"]),
        "now": now,
        "log_tail": tail,
    })
print(json.dumps({
    "packages": out,
    "setup_progress_present": os.path.isfile(spec.get("setup_progress") or ""),
}))
"""


def probe_install_files(ex: Any, runs_root: str, rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Read partial bytes, pid, and exit code for each package. Does not download."""
    checks = []
    root = str(runs_root).rstrip("/")
    for package, resource in rows.items():
        layout = remote_demo_layout(runs_root, package, resource)
        archive = layout["archive"]
        checks.append({
            "package": package,
            "archive": archive,
            "part": archive + ".part",
            "pid": archive + ".install.pid",
            "exit": archive + ".install.exit",
            "log": archive + ".install.log",
            "destination": layout["destination"],
        })
    from .setup_progress import setup_progress_rel

    payload = json.dumps({
        "checks": checks,
        "setup_progress": f"{root}/{setup_progress_rel()}" if setup_progress_rel() else "",
    })
    script = _PROGRESS_PY.replace(
        "spec = json.loads(sys.stdin.read())",
        "spec = json.loads(" + json.dumps(payload) + ")",
        1,
    )
    result = ex.run("python3 - <<'PY'\n" + script + "\nPY", timeout=60, effect=False)
    if not result.ok:
        detail = (result.stderr or result.stdout or "install progress probe failed").strip()
        return {"ok": False, "error": detail}
    try:
        parsed = json.loads((result.stdout or "").strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {"ok": False, "error": "install progress probe returned no result"}
    if isinstance(parsed, dict):
        packages = parsed.get("packages")
        setup_present = bool(parsed.get("setup_progress_present"))
    elif isinstance(parsed, list):
        packages = parsed
        setup_present = False
    else:
        return {"ok": False, "error": "install progress probe returned no package list"}
    if not isinstance(packages, list):
        return {"ok": False, "error": "install progress probe returned no package list"}
    return {"ok": True, "packages": packages, "setup_progress_present": setup_present}


def _size_label(nbytes: int) -> str:
    if nbytes >= 1024 ** 3:
        return f"{nbytes / 1024 ** 3:.1f} GiB"
    if nbytes >= 1024 ** 2:
        return f"{nbytes / 1024 ** 2:.1f} MiB"
    if nbytes >= 1024:
        return f"{nbytes / 1024:.0f} KiB"
    return f"{nbytes} B"


def _remain_text(seconds: float) -> str:
    if seconds < 90:
        return f"about {max(1, int(round(seconds)))}s left"
    return f"about {max(1, int(round(seconds / 60)))} min left"


def _elapsed_label(seconds: float) -> str:
    whole = max(0, int(round(seconds)))
    minutes, sec = divmod(whole, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min {sec} s"
    if minutes:
        return f"{minutes} min {sec} s"
    return f"{sec} s"


def _rate_label(present: int, elapsed: float) -> str | None:
    if elapsed < 5 or present <= 0:
        return None
    per_sec = present / elapsed
    if per_sec >= 1024 ** 2:
        return f"{per_sec / 1024 ** 2:.1f} MiB/s"
    if per_sec >= 10 * 1024:
        return f"{per_sec / 1024:.0f} KB/s"
    if per_sec >= 1024:
        return f"{per_sec / 1024:.1f} KB/s"
    return f"{per_sec:.0f} B/s"


def classify_download(
    observed: dict[str, Any],
    *,
    ready: bool,
    expected: int,
    package: str,
    filename: str,
    version: str = "",
    part_path: str = "",
    destination: str = "",
) -> dict[str, Any]:
    """Turn one host stat into a package row. ``ready`` is the unpacked tree."""
    expected = max(0, int(expected))
    part_bytes = max(0, int(observed.get("part_bytes") or 0))
    archive_bytes = max(0, int(observed.get("archive_bytes") or 0))
    alive = bool(observed.get("alive"))
    exit_code = observed.get("exit_code")
    try:
        exit_code = int(exit_code) if exit_code is not None else None
    except (TypeError, ValueError):
        exit_code = None
    pid = observed.get("pid")
    try:
        pid = int(pid) if pid is not None else None
    except (TypeError, ValueError):
        pid = None
    if ready:
        state, present = "ready", expected
    elif alive and part_bytes > 0:
        state, present = "downloading", part_bytes
    elif alive and archive_bytes > 0:
        state, present = "unpacking", archive_bytes
    elif alive:
        state, present = "downloading", 0
    elif exit_code not in (None, 0):
        state, present = "failed", max(part_bytes, archive_bytes)
    elif part_bytes > 0 or archive_bytes > 0:
        state, present = "stopped", max(part_bytes, archive_bytes)
    else:
        state, present = "absent", 0
    if expected:
        present = min(present, expected)
    pct = 0.0 if expected <= 0 else round(100.0 * present / expected, 2)
    if state == "ready":
        pct = 100.0
    remaining = None
    elapsed = None
    rate = None
    started = observed.get("started_at")
    now = observed.get("now")
    if (
        state == "downloading"
        and isinstance(started, (int, float))
        and isinstance(now, (int, float))
    ):
        elapsed = max(0.0, float(now) - float(started))
        if elapsed >= 5 and present > 0:
            rate = _rate_label(present, elapsed)
            if expected > present:
                remaining = round((expected - present) / (present / elapsed), 1)
    error = None
    if state in {"failed", "stopped"} and observed.get("log_tail"):
        error = str(observed.get("log_tail"))
    return {
        "package": package,
        "version": str(version or ""),
        "filename": filename,
        "state": state,
        "ready": state == "ready",
        "bytes_present": int(present),
        "bytes_expected": expected,
        "size_present_label": _size_label(int(present)),
        "size_expected_label": _size_label(expected),
        "pct": pct,
        "pid": pid if state in {"downloading", "unpacking", "failed", "stopped"} else None,
        "alive": alive,
        "command": str(observed.get("command") or "") if alive else "",
        "part_path": str(observed.get("part_path") or part_path or ""),
        "destination": str(observed.get("destination") or destination or ""),
        "destination_exists": bool(observed.get("destination_exists")),
        "exit_code": exit_code,
        "error": error,
        "elapsed_seconds": round(elapsed, 1) if elapsed is not None else None,
        "elapsed_label": _elapsed_label(elapsed) if elapsed is not None else None,
        "rate_label": rate,
        "remaining_seconds": remaining,
        "remaining_label": _remain_text(remaining) if remaining else None,
    }


def _status_phrase(row: dict[str, Any]) -> str:
    from .job_health import _fmt_pct

    state = str(row.get("state") or "")
    if state == "absent":
        return "not started"
    if state == "ready":
        return "unpacked"
    if state == "downloading":
        return f"downloading, {_fmt_pct(row.get('pct'))}"
    if state == "unpacking":
        return "unpacking"
    if state == "failed":
        return f"failed, exit {row.get('exit_code')}"
    if state == "stopped":
        return "stopped"
    return state


def _process_sentence(active: dict[str, Any]) -> str:
    command = str(active.get("command") or "the install script")
    path = str(active.get("part_path") or "the partial archive")
    exit_code = active.get("exit_code")
    exit_text = "none" if exit_code is None else str(exit_code)
    error = str(active.get("error") or "none")
    dest = str(active.get("destination") or "the unpack directory")
    if active.get("destination_exists"):
        dest_text = f"Unpack directory {dest} is already present."
    else:
        dest_text = (
            f"Unpack directory {dest} is not present yet. "
            "It appears after this partial file finishes and its checksum is checked."
        )
    return (
        f"Process {active.get('pid')} is still running {command} and writing {path}. "
        f"Exit code: {exit_text}. Error: {error}. {dest_text}"
    )


def _package_table(rows: list[dict[str, Any]]) -> str:
    lines = ["| Package | Size | Status |", "| --- | --- | --- |"]
    for row in rows:
        version = str(row.get("version") or "").strip()
        name = str(row["package"]) + (f" {version}" if version else "")
        lines.append(
            f"| {name} | {row.get('size_expected_label') or _size_label(int(row['bytes_expected']))} | {_status_phrase(row)} |"
        )
    return "\n".join(lines)


def build_demo_download_report(
    rows: list[dict[str, Any]],
    *,
    scenario: str | None,
    plan_order: str = "",
    setup_started: bool = False,
) -> dict[str, Any]:
    """Current package, scenario bytes, package table, and the confirmed plan."""
    from .job_health import _fmt_pct, render_bar

    expected = sum(int(row["bytes_expected"]) for row in rows)
    present = sum(min(int(row["bytes_present"]), int(row["bytes_expected"])) for row in rows)
    overall = 0.0 if expected <= 0 else round(100.0 * present / expected, 2)
    active = next(
        (row for row in rows if row["state"] in {"downloading", "unpacking", "failed", "stopped"}),
        None,
    )
    in_progress = any(row["state"] in {"downloading", "unpacking"} for row in rows)
    if rows and all(row["state"] == "ready" for row in rows):
        step = 100.0
        active_name = None
        step_bits = ["demo packages unpacked"]
    elif active is None:
        pending = next((row for row in rows if row["state"] != "ready"), None)
        if pending is None:
            step = 0.0
            active_name = None
            step_bits = ["no demo download is running"]
        else:
            step = float(pending["pct"])
            active_name = str(pending["package"])
            step_bits = ["not started" if pending["state"] == "absent" else str(pending["state"])]
    else:
        step = float(active["pct"])
        active_name = str(active["package"])
        action = "download" if active["state"] == "downloading" else str(active["state"])
        step_bits = [
            f"{_size_label(int(active['bytes_present']))} / {_size_label(int(active['bytes_expected']))}",
        ]
        if active.get("elapsed_label"):
            step_bits.append(f"elapsed {active['elapsed_label']}")
        if active.get("rate_label"):
            step_bits.append(f"about {active['rate_label']}")
        if active.get("remaining_label"):
            step_bits.append(str(active["remaining_label"]))
        step_title = f"Current step · {active_name} {action}"
    if active is None:
        step_title = (
            f"Current step · {active_name}" if active_name else "Current step · demo packages"
        )
    step_detail = " · ".join(step_bits)
    started = [row for row in rows if row["state"] != "absent"]
    if len(started) == 1 and any(row["state"] == "absent" for row in rows):
        overall_detail = f"only {started[0]['package']} has started"
    else:
        overall_detail = f"demo packages {_size_label(present)} / {_size_label(expected)}"
    step_bar = render_bar(step)
    package_bar = render_bar(overall)
    sections = [
        step_title,
        f"{step_bar}  {_fmt_pct(step)}  ·  {step_detail}",
    ]
    if active is not None and active["state"] in {"downloading", "unpacking"}:
        sections.extend(["", _process_sentence(active)])
    sections.extend([
        "",
        "Overall progress",
        f"{package_bar}  {_fmt_pct(overall)}  ·  {overall_detail}",
        "",
        _package_table(rows),
    ])
    if plan_order:
        sections.extend([
            "",
            "Plan",
            plan_order,
        ])
    summary = "\n".join(sections)
    if in_progress and active_name:
        note = (
            f"{active_name} is still transferring on the execution host. "
            "Do not start another prepare_demo."
        )
    elif active is not None and active["state"] == "failed":
        note = f"{active_name} stopped with exit code {active.get('exit_code')}."
    elif active is not None and active["state"] == "stopped":
        note = f"{active_name} has a partial file and the install process is not running."
    elif rows and all(row["state"] == "ready" for row in rows):
        note = "The demo packages for this scenario are unpacked."
    else:
        note = "No demo package download is running on the execution host."
    return {
        "scenario": scenario,
        "measured": any(row["state"] != "absent" for row in rows),
        "in_progress": in_progress,
        "active_package": active_name,
        "bytes_present": present,
        "bytes_expected": expected,
        "packages": rows,
        "plan": {
            "started": bool(setup_started),
            "order": plan_order,
        },
        "bars": {
            "overall_pct": overall,
            "step_pct": step,
            "current_package": active_name,
            "text": summary,
            "overall_label": _fmt_pct(overall),
            "step_label": _fmt_pct(step),
        },
        "summary": summary,
        "note": note,
    }
