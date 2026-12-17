"""Python runtime owned by this checkout.

Footprint MCP and HPC MCP share this checkout's core environment. The
directory is ``<repository>/runtime``. Another checkout, including Clean, has
its own tree and is not used. The repository is not installed into the
environment. A valid environment is reused without calling uv and without
rewriting its marker or manifest. A missing or damaged environment is reported
unless the caller asked to install. System Python, the Codex interpreter, and
a user-level cache are refused.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

PYTHON_VERSION = "3.12.13"
SCHEMA_VERSION = 1

_PACKAGE = Path(__file__).resolve().parent
_AGENT = _PACKAGE.parent
_REPO = _AGENT.parent


def repository_root() -> Path:
    return _REPO


def runtime_root() -> Path:
    """This checkout's runtime. An override must stay inside the checkout."""
    override = os.environ.get("YETI_RUNTIME_ROOT", "").strip()
    if not override:
        return _REPO / "runtime"
    root = Path(override).expanduser().resolve()
    try:
        root.relative_to(_REPO.resolve())
    except ValueError as exc:
        raise RuntimeError(
            f"YETI_RUNTIME_ROOT {root} is outside {_REPO}. "
            "This checkout does not use another repository or a user-level cache."
        ) from exc
    return root


def python_install_dir() -> Path:
    return runtime_root() / "python"


def uv_cache_dir() -> Path:
    return runtime_root() / "uv-cache"


def _lock_override(name: str, default: Path) -> Path:
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else default


def core_lock_file() -> Path:
    return _lock_override("YETI_RUNTIME_CORE_LOCK", _AGENT / "requirements-runtime-core.lock")


def host_bio_lock_file() -> Path:
    return _lock_override(
        "YETI_RUNTIME_HOST_BIO_LOCK",
        _AGENT / "requirements-runtime-host-bio.lock",
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def core_lock_sha256() -> str:
    return _sha256_file(core_lock_file())


def component_digest(component: str) -> str:
    """Identity of one environment."""
    if component == "core":
        return core_lock_sha256()
    if component == "dev":
        raise ValueError("this tree has no development environment")
    if component == "host-bio":
        return _sha256_file(host_bio_lock_file())
    raise ValueError(f"unknown runtime component {component}")


def env_prefix(component: str, digest: str | None = None) -> Path:
    token = digest if digest is not None else component_digest(component)
    return runtime_root() / "envs" / f"{component}-{token}"


def _norm(name: str) -> str:
    return name.lower().replace("_", "-")


def parse_lock(path: Path) -> dict[str, str]:
    found: dict[str, str] = {}
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        body = line.split("#", 1)[0].strip()
        if not body or "==" not in body:
            continue
        name, version = body.split("==", 1)
        found[name.strip()] = version.strip()
    if not found:
        raise RuntimeError(f"{path} does not pin any distributions")
    return found


def pins_for(component: str) -> dict[str, str]:
    pins = parse_lock(core_lock_file()) if component != "host-bio" else {}
    if component == "core":
        return pins
    if component == "dev":
        raise ValueError("this tree has no development environment")
    if component == "host-bio":
        return parse_lock(host_bio_lock_file())
    raise ValueError(f"unknown runtime component {component}")


def find_uv() -> Path:
    """Return this checkout's uv. A uv on PATH is not used."""
    runtime_uv = runtime_root() / "bin" / "uv"
    if runtime_uv.is_file() and os.access(runtime_uv, os.X_OK):
        return runtime_uv
    raise RuntimeError(
        f"uv is missing at {runtime_uv}. Run scripts/setup_mcp_venv.sh. "
        "That installs the pinned uv for this operating system. A uv on PATH is not used."
    )


def _uv_env() -> dict[str, str]:
    env = os.environ.copy()
    env["UV_PYTHON_INSTALL_DIR"] = str(python_install_dir())
    env["UV_CACHE_DIR"] = str(uv_cache_dir())
    env["UV_NO_MODIFY_PATH"] = "1"
    env["UV_NO_PROJECT"] = "1"
    env["UV_MANAGED_PYTHON"] = "1"
    env.pop("VIRTUAL_ENV", None)
    return env


def python_path_errors(path: Path) -> list[str]:
    """Refuse an interpreter that is not the controlled 3.12.13 install."""
    try:
        resolved = path.resolve()
    except OSError:
        return [f"interpreter is not readable: {path}"]
    text = str(resolved)
    errors: list[str] = []
    if "codex-runtimes" in text:
        errors.append(f"interpreter is the Codex runtime: {resolved}")
    install = python_install_dir().resolve()
    if install not in resolved.parents and resolved != install:
        errors.append(f"interpreter {resolved} is outside {install}")
    return errors


def controlled_python(*, allow_install: bool) -> Path:
    uv = find_uv()
    env = _uv_env()
    python_install_dir().mkdir(parents=True, exist_ok=True)
    uv_cache_dir().mkdir(parents=True, exist_ok=True)
    find = subprocess.run(
        [str(uv), "python", "find", "--managed-python", "--no-project", PYTHON_VERSION],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if find.returncode != 0:
        if not allow_install:
            detail = (find.stderr or find.stdout or "").strip()
            raise RuntimeError(
                f"controlled Python {PYTHON_VERSION} is not installed"
                + (f": {detail}" if detail else "")
            )
        from .execution_entry import auxiliary_process_block, finish_auxiliary

        blocked = auxiliary_process_block("interpreter_install", source="uv")
        if blocked:
            raise RuntimeError(blocked)
        install = subprocess.run(
            [str(uv), "python", "install", PYTHON_VERSION],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        finish_auxiliary("interpreter_install", "SUCCESS" if install.returncode == 0 else "FAILED")
        if install.returncode != 0:
            detail = (install.stderr or install.stdout or "").strip()
            raise RuntimeError(f"failed to install Python {PYTHON_VERSION}: {detail}")
        find = subprocess.run(
            [str(uv), "python", "find", "--managed-python", "--no-project", PYTHON_VERSION],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        if find.returncode != 0:
            detail = (find.stderr or find.stdout or "").strip()
            raise RuntimeError(f"Python {PYTHON_VERSION} is not visible after install: {detail}")
    path = Path(find.stdout.strip())
    errors = python_path_errors(path)
    if errors:
        raise RuntimeError("; ".join(errors))
    version = subprocess.check_output(
        [str(path), "-c", "import sys; print(sys.version.split()[0])"],
        text=True,
    ).strip()
    if version != PYTHON_VERSION:
        raise RuntimeError(f"controlled interpreter is Python {version}, expected {PYTHON_VERSION}")
    return path.resolve()


def _marker_path(prefix: Path) -> Path:
    return prefix / ".yeti-runtime.json"


def read_marker(prefix: Path) -> dict:
    path = _marker_path(prefix)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _installed_versions(python: Path) -> dict[str, str]:
    code = (
        "import json\n"
        "from importlib.metadata import distributions\n"
        "print(json.dumps({d.metadata['Name']: d.version for d in distributions()}))\n"
    )
    out = subprocess.check_output([str(python), "-c", code], text=True)
    loaded = json.loads(out)
    return {_norm(name): version for name, version in loaded.items()}


def _interpreter_facts(python: Path) -> dict[str, str]:
    code = (
        "import sys\n"
        "print(sys.version.split()[0])\n"
        "print(sys.prefix)\n"
        "print(sys.base_prefix)\n"
    )
    out = subprocess.check_output([str(python), "-c", code], text=True).splitlines()
    if len(out) != 3:
        raise RuntimeError(f"interpreter probe returned {out!r}")
    return {"version": out[0].strip(), "prefix": out[1].strip(), "base_prefix": out[2].strip()}


def _pyvenv_errors(prefix: Path) -> list[str]:
    path = prefix / "pyvenv.cfg"
    if not path.is_file():
        return ["pyvenv.cfg is missing"]
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    errors: list[str] = []
    declared = values.get("version") or ""
    if declared and not (declared == PYTHON_VERSION or PYTHON_VERSION.startswith(declared + ".")):
        errors.append(f"pyvenv version is {declared}")
    if values.get("include-system-site-packages", "false").lower() != "false":
        errors.append("pyvenv includes system site-packages")
    home = values.get("home") or values.get("executable") or ""
    if not home or not _within(Path(home), python_install_dir()):
        errors.append(f"pyvenv home is not the controlled Python: {home or 'missing'}")
    if "codex-runtimes" in home:
        errors.append("pyvenv home is the Codex runtime")
    return errors


def environment_problems(
    prefix: Path, component: str, digest: str, *, require_marker: bool = True
) -> list[str]:
    python = prefix / "bin" / "python"
    if not python.is_file() or not os.access(python, os.X_OK):
        return [f"interpreter missing: {python}"]
    errors = _pyvenv_errors(prefix)
    try:
        facts = _interpreter_facts(python)
    except (OSError, subprocess.CalledProcessError, RuntimeError) as exc:
        return errors + [f"interpreter probe failed: {exc}"]
    if facts["version"] != PYTHON_VERSION:
        errors.append(f"Python {facts['version']} is not {PYTHON_VERSION}")
    if Path(facts["prefix"]).resolve() != prefix.resolve():
        errors.append(f"prefix is {facts['prefix']}, expected {prefix}")
    base = Path(facts["base_prefix"])
    if not _within(base, python_install_dir()):
        errors.append(f"base interpreter {base} is not the controlled Python")
    if "codex-runtimes" in str(base):
        errors.append(f"base interpreter is the Codex runtime: {base}")
    try:
        installed = _installed_versions(python)
    except (OSError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        return errors + [f"distribution probe failed: {exc}"]
    for name, version in pins_for(component).items():
        have = installed.get(_norm(name))
        if have != version:
            errors.append(f"{name}=={have or 'missing'}, lock requires {version}")
    if component != "host-bio":
        imported = subprocess.run(
            [str(python), "-c", "import mcp, yaml, certifi, jsonschema, pydantic, cryptography"],
            check=False,
            capture_output=True,
            text=True,
        )
        if imported.returncode != 0:
            detail = (imported.stderr or imported.stdout or "").strip().splitlines()
            errors.append("startup imports failed: " + (detail[-1] if detail else "import failed"))
    else:
        imported = subprocess.run(
            [str(python), "-c", "import pysam"],
            check=False,
            capture_output=True,
            text=True,
        )
        if imported.returncode != 0:
            detail = (imported.stderr or imported.stdout or "").strip().splitlines()
            errors.append("pysam import failed: " + (detail[-1] if detail else "import failed"))
    if require_marker:
        marker = read_marker(prefix)
        if marker.get("lock_sha256") != digest:
            errors.append(
                "environment marker does not match the lock digest "
                f"{digest}"
            )
    return errors


def _sync_file(component: str, digest: str) -> Path:
    if component == "core":
        return core_lock_file()
    if component == "host-bio":
        return host_bio_lock_file()
    raise ValueError("this tree has no development environment")


def _reset_env(prefix: Path) -> None:
    resolved = prefix.resolve()
    envs = (runtime_root() / "envs").resolve()
    if envs not in resolved.parents:
        raise RuntimeError(f"refusing to remove {resolved}")
    shutil.rmtree(resolved)


def _write_marker(prefix: Path, component: str, digest: str, action: str) -> None:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "component": component,
        "python_version": PYTHON_VERSION,
        "lock_sha256": digest,
        "action": action,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    _marker_path(prefix).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _update_manifest(info: dict[str, str]) -> None:
    path = runtime_root() / "manifest.json"
    current: dict = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current = loaded
        except (OSError, json.JSONDecodeError):
            current = {}
    components = current.get("components")
    if not isinstance(components, dict):
        components = {}
    components[info["component"]] = {
        "lock_sha256": info["lock_sha256"],
        "prefix": info["prefix"],
        "interpreter": info["interpreter"],
        "status": info["status"],
        "python_version": info["python_version"],
    }
    payload = {
        "schema_version": SCHEMA_VERSION,
        "python_version": PYTHON_VERSION,
        "python_install_dir": str(python_install_dir()),
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "components": components,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def resolve_runtime(component: str = "core", *, create: bool = False) -> dict[str, str]:
    """Return the environment identity.

    A valid environment is returned without calling uv and without writing the
    marker or manifest. ``create=True`` installs or repairs only when the
    environment is missing or does not match the lock. It does not rebuild a
    valid environment.
    """
    if component not in {"core", "dev", "host-bio"}:
        raise RuntimeError(f"unknown runtime component {component}")
    digest = component_digest(component)
    prefix = env_prefix(component, digest)
    problems = (
        environment_problems(prefix, component, digest)
        if prefix.exists()
        else [f"environment is missing: {prefix}"]
    )
    if not problems:
        python = prefix / "bin" / "python"
        facts = _interpreter_facts(python)
        return {
            "status": "reused",
            "component": component,
            "interpreter": str(python),
            "python_version": PYTHON_VERSION,
            "lock_sha256": digest,
            "prefix": str(prefix.resolve()),
            "base_python": facts["base_prefix"],
        }
    if not create:
        raise RuntimeError("runtime check failed: " + "; ".join(problems))
    base = controlled_python(allow_install=True)
    action = "created" if not (prefix / "bin" / "python").is_file() else "repaired"
    uv = find_uv()
    env = _uv_env()
    recreate = _pyvenv_errors(prefix) or any(
        item.startswith("startup imports failed") or item.startswith("pysam import failed")
        for item in problems
    )
    if recreate:
        if prefix.exists():
            _reset_env(prefix)
        prefix.parent.mkdir(parents=True, exist_ok=True)
        created = subprocess.run(
            [str(uv), "venv", "--python", str(base), str(prefix)],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        if created.returncode != 0:
            detail = (created.stderr or created.stdout or "").strip()
            raise RuntimeError(f"failed to create {prefix}: {detail}")
    synced = subprocess.run(
        [
            str(uv),
            "pip",
            "sync",
            "--python",
            str(prefix / "bin" / "python"),
            str(_sync_file(component, digest)),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    if synced.returncode != 0:
        detail = (synced.stderr or synced.stdout or "").strip()
        raise RuntimeError(f"failed to install {component} from the lock: {detail}")
    for stream in (synced.stdout, synced.stderr):
        text = (stream or "").strip()
        if text:
            print(text, file=sys.stderr)
    problems = environment_problems(
        prefix, component, digest, require_marker=False
    )
    if problems:
        raise RuntimeError("runtime still invalid after install: " + "; ".join(problems))
    _write_marker(prefix, component, digest, action)
    info = {
        "status": action,
        "component": component,
        "interpreter": str(prefix / "bin" / "python"),
        "python_version": PYTHON_VERSION,
        "lock_sha256": digest,
        "prefix": str(prefix.resolve()),
        "base_python": str(base),
    }
    _update_manifest(info)
    return info


def assess_process_runtime() -> list[str]:
    """Errors for the process that is importing this module. Does not install."""
    errors: list[str] = []
    version = sys.version.split()[0]
    if version != PYTHON_VERSION:
        errors.append(f"Python {version} is not controlled Python {PYTHON_VERSION}")
    prefix = Path(sys.prefix).resolve()
    base = Path(sys.base_prefix).resolve()
    try:
        expected = env_prefix("core").resolve()
        digest = core_lock_sha256()
    except OSError as exc:
        return errors + [f"core lock is not readable: {exc}"]
    if prefix != expected:
        errors.append(f"Python prefix is {prefix}, expected shared core runtime {expected}")
    if not _within(base, python_install_dir()):
        errors.append(f"base interpreter {base} is not the controlled Python")
    if "codex-runtimes" in str(base):
        errors.append(f"base interpreter is the Codex runtime: {base}")
    executable = Path(sys.executable)
    resolved = executable.resolve()
    if not _within(resolved, python_install_dir()) and not _within(executable, expected):
        errors.append(f"executable {resolved} is not the controlled runtime")
    if "codex-runtimes" in str(resolved):
        errors.append(f"executable resolves to the Codex runtime: {resolved}")
    if errors:
        return errors
    marker = read_marker(prefix)
    if marker.get("lock_sha256") != digest:
        errors.append(
            "shared runtime marker does not match the checkout core lock "
            f"{digest}"
        )
    import importlib.metadata as metadata

    installed: dict[str, str] = {}
    for name in parse_lock(core_lock_file()):
        try:
            installed[_norm(name)] = metadata.version(name)
        except metadata.PackageNotFoundError:
            installed[_norm(name)] = ""
    for name, required in parse_lock(core_lock_file()).items():
        have = installed.get(_norm(name)) or ""
        if have != required:
            errors.append(f"{name}=={have or 'missing'}, core lock requires {required}")
    return errors
