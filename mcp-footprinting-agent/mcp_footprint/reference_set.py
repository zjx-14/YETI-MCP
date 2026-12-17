"""Zenodo Reference Set (FIMO∩ChIP) — plan/stage/import for evaluate; no evaluate-time fetch."""

from __future__ import annotations

import hashlib
import json
import shlex
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Callable

from .chip_unions import chip_union_plan
from .config import Config
from .fimo_staging import canonical_fimo_root, fimo_cache_ready, fimo_plan

ExistsFn = Callable[[str], bool]

_PER_TF_ARCHIVE = {"K562": "per_tf_k562", "GM12878": "per_tf_gm12878"}
_CONFIRMED_DOWNLOADS: set[str] = set()
_EVALUATE_GT_STAGING_CONFIRMED: set[str] = set()
_CALL_DOWNLOADS: ContextVar[set[str] | None] = ContextVar(
    "yeti_call_reference_downloads", default=None,
)
_CALL_GT: ContextVar[set[str] | None] = ContextVar("yeti_call_evaluate_gt", default=None)


def _download_ids() -> set[str]:
    bound = _CALL_DOWNLOADS.get()
    return _CONFIRMED_DOWNLOADS if bound is None else bound


def _gt_roots() -> set[str]:
    bound = _CALL_GT.get()
    return _EVALUATE_GT_STAGING_CONFIRMED if bound is None else bound


def bind_reference_confirmations() -> tuple[Token[set[str] | None], Token[set[str] | None]] | None:
    """Copy download and ground-truth approval onto this call."""
    if _CALL_DOWNLOADS.get() is not None or _CALL_GT.get() is not None:
        return None
    return (
        _CALL_DOWNLOADS.set(set(_CONFIRMED_DOWNLOADS)),
        _CALL_GT.set(set(_EVALUATE_GT_STAGING_CONFIRMED)),
    )


def reset_reference_confirmations(
    tokens: tuple[Token[set[str] | None], Token[set[str] | None]] | None,
) -> None:
    if tokens is None:
        return
    downloads, roots = tokens
    _CALL_GT.reset(roots)
    _CALL_DOWNLOADS.reset(downloads)


def reset_reference_set_session_for_tests() -> None:
    _CONFIRMED_DOWNLOADS.clear()
    _EVALUATE_GT_STAGING_CONFIRMED.clear()
    downloads = _CALL_DOWNLOADS.get()
    if downloads is not None:
        downloads.clear()
    roots = _CALL_GT.get()
    if roots is not None:
        roots.clear()


def confirm_reference_set_download(archive_ids: list[str] | None = None) -> list[str]:
    """Record download approval for this call. It is not kept for the next call."""
    archives = archive_ids or ["tf_lists", "global_merged", "per_tf_k562", "per_tf_gm12878"]
    chosen = _download_ids()
    for aid in archives:
        chosen.add(str(aid))
    return sorted(chosen)


def reference_set_download_confirmed(archive_id: str) -> bool:
    return str(archive_id) in _download_ids()


def confirm_evaluate_gt_staging(cfg: Config) -> str:
    """Record ground-truth staging approval for this call."""
    root = str(cfg.runs_root or "").strip()
    if root:
        _gt_roots().add(root)
    return root


def evaluate_gt_staging_confirmed(cfg: Config) -> bool:
    root = str(cfg.runs_root or "").strip()
    if root and root in _gt_roots():
        return True
    from .request_plan import current_request_plan

    plan = current_request_plan()
    return bool(isinstance(plan, dict) and plan.get("evaluate_gt_staging_confirmed"))


def _archives(cfg: Config) -> dict[str, dict[str, Any]]:
    raw = (cfg.benchmark_reference_set or {}).get("archives") or {}
    return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}


def staging_dir(cfg: Config) -> str:
    return str((cfg.benchmark_reference_set or {}).get("staging_dir") or "").strip()


def evaluate_cache_root(cfg: Config) -> str:
    ref = cfg.benchmark_reference_set or {}
    root = str(ref.get("evaluate_cache_root") or "").strip()
    if root:
        return root
    base = staging_dir(cfg)
    return f"{base}/evaluate_gt" if base else ""


def _read_tf_lines(path: Path) -> list[str]:
    names: list[str] = []
    if not path.is_file():
        return names
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        text = line.split("#", 1)[0].strip()
        if text:
            names.append(text)
    return names


def _path_fingerprint(path: Path) -> str:
    p = path.resolve()
    if not p.exists():
        return f"{p}:missing"
    st = p.stat()
    return f"{p}:{st.st_mtime_ns}:{st.st_size}"


def _tf_list_digest(tf_list: Path) -> str:
    names = sorted(_read_tf_lines(tf_list))
    return hashlib.sha256("\n".join(names).encode()).hexdigest()[:16]


def motif_region_cache_key(chip_bed: Path, fimo_root: Path, tf_list: Path) -> str:
    raw = "|".join(
        [_path_fingerprint(chip_bed), _path_fingerprint(fimo_root), _tf_list_digest(tf_list)]
    )
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def infer_cell_line(cfg: Config, *, cell_line: str | None, chip_bed: str | None) -> str | None:
    if cell_line:
        return str(cell_line)
    if chip_bed:
        for key, path in (cfg.chip_bed_map or {}).items():
            if path and path == chip_bed:
                return str(key)
    return None


def staged_tf_list_path(cfg: Config, cell_line: str) -> str:
    base = staging_dir(cfg)
    if not base:
        return ""
    fname = f"tf_list.chip_{cell_line.lower()}.txt"
    return str(Path(base) / fname)


def per_tf_staging_dir(cfg: Config, cell_line: str) -> str:
    aid = _PER_TF_ARCHIVE.get(cell_line)
    if not aid:
        return ""
    entry = _archives(cfg).get(aid) or {}
    return str(entry.get("extract_to") or "").strip()


def linked_cache_key_dir(cfg: Config, *, chip_bed: str, fimo_root: str, tf_list: str) -> str:
    if not chip_bed or not fimo_root or not tf_list:
        return ""
    key = motif_region_cache_key(Path(chip_bed), Path(fimo_root), Path(tf_list))
    root = evaluate_cache_root(cfg)
    if not root:
        return ""
    return str(Path(root) / "cache" / "motif_region_bound" / key)


def user_motif_region_key_dir(
    cache_root: str, *, chip_bed: str, fimo_root: str, tf_list: str,
) -> str:
    if not cache_root or not chip_bed or not fimo_root or not tf_list:
        return ""
    key = motif_region_cache_key(Path(chip_bed), Path(fimo_root), Path(tf_list))
    return str(Path(cache_root) / "cache" / "motif_region_bound" / key)


def user_merged_gt_bed(cache_root: str, *, chip_bed: str, fimo_root: str, tf_list: str) -> str:
    if not cache_root:
        return ""
    key = motif_region_cache_key(Path(chip_bed), Path(fimo_root), Path(tf_list))
    return str(Path(cache_root) / "cache" / "merged_fimo_chip_gt" / f"{key}.bed")


def _local_nonempty_file(path: str) -> bool:
    try:
        p = Path(path)
        return p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def _local_is_dir(path: str) -> bool:
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def _path_exists(path: str, exists: ExistsFn, *, want_file: bool) -> bool:
    if not str(path or "").strip():
        return False
    if exists(path):
        if want_file and _local_nonempty_file(path):
            return True
        if want_file and not Path(path).is_file():
            return True
        if not want_file:
            return True
    if want_file:
        return _local_nonempty_file(path)
    return _local_is_dir(path)


def _fimo_root_minimally_usable(fimo_root: str, exists: ExistsFn) -> bool:
    if not _path_exists(fimo_root, exists, want_file=False):
        return False
    p = Path(fimo_root)
    if not p.is_dir():
        return bool(exists(fimo_root))
    for tf_dir in p.iterdir():
        if not tf_dir.is_dir():
            continue
        for sub in tf_dir.iterdir():
            if sub.is_dir() and (sub / "fimo.tsv").is_file():
                if _local_nonempty_file(str(sub / "fimo.tsv")):
                    return True
        if (tf_dir / "fimo.tsv").is_file() and _local_nonempty_file(str(tf_dir / "fimo.tsv")):
            return True
    cache = p / "_sorted_bed_cache"
    if cache.is_dir() and any(cache.glob("*.bed6")):
        return True
    return False


def _meta_compatible_with_inputs(
    meta: dict[str, Any],
    *,
    chip_bed: str,
    fimo_root: str,
    tf_list: str,
    cache_key: str,
) -> bool:
    if not meta:
        return True
    if meta.get("cache_key") and meta.get("cache_key") != cache_key:
        return False
    try:
        if meta.get("chip_bed") and meta["chip_bed"] != str(Path(chip_bed).resolve()):
            return False
        if meta.get("fimo_root") and meta["fimo_root"] != str(Path(fimo_root).resolve()):
            return False
        if meta.get("tf_list_digest") and meta["tf_list_digest"] != _tf_list_digest(Path(tf_list)):
            return False
    except OSError:
        return False
    return True


def _provenance_from_meta(meta: dict[str, Any] | None) -> str:
    if not meta:
        return "legacy_or_unknown"
    if meta.get("imported_from") == "zenodo_reference_set":
        return "zenodo_reference_set"
    if meta.get("gt_source") == "computed_fimo_chip":
        return "computed_fimo_chip"
    return "legacy_or_unknown"


def validate_motif_region_cache_dir(
    key_dir: str,
    tf_list: str,
    exists: ExistsFn,
    *,
    chip_bed: str = "",
    fimo_root: str = "",
    require_global_bed: str = "",
) -> dict[str, Any]:
    """Check per-TF bound cache under a motif_region_bound key directory."""
    issues: list[str] = []
    tfs = _read_tf_lines(Path(tf_list)) if tf_list else []
    if not key_dir:
        issues.append("missing_key_dir")
        return {"status": "missing", "per_tf_ready": False, "global_gt_ready": False, "issues": issues}
    if not exists(key_dir) and not _local_is_dir(key_dir):
        issues.append("key_dir_missing")
        return {"status": "missing", "per_tf_ready": False, "global_gt_ready": False, "issues": issues}
    if not tfs:
        issues.append("tf_list_empty")
        return {"status": "invalid", "per_tf_ready": False, "global_gt_ready": False, "issues": issues}

    meta: dict[str, Any] | None = None
    meta_path = Path(key_dir) / "meta.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            issues.append("meta_invalid")
    if meta and chip_bed and fimo_root and tf_list:
        cache_key = motif_region_cache_key(Path(chip_bed), Path(fimo_root), Path(tf_list))
        if not _meta_compatible_with_inputs(
            meta, chip_bed=chip_bed, fimo_root=fimo_root, tf_list=tf_list, cache_key=cache_key,
        ):
            issues.append("meta_fingerprint_stale")

    probe_tfs = [tfs[0], tfs[-1]] if len(tfs) > 1 else tfs[:1]
    for tf in probe_tfs:
        safe = tf.replace("/", "_").replace("\\", "_")
        bound = str(Path(key_dir) / f"{safe}.bound.tsv")
        if not _path_exists(bound, exists, want_file=True):
            issues.append(f"missing_or_empty_bound:{tf}")
    per_tf_ready = not any(i.startswith("missing_or_empty") for i in issues) and "tf_list_empty" not in issues

    global_gt_ready = True
    if require_global_bed:
        global_gt_ready = _path_exists(require_global_bed, exists, want_file=True)
        if not global_gt_ready:
            issues.append("missing_or_empty_global_gt")

    if per_tf_ready and global_gt_ready and not issues:
        status = "ready"
    elif issues and any(x.startswith("meta_fingerprint") for x in issues):
        status = "stale"
    elif per_tf_ready and not global_gt_ready:
        status = "incomplete"
    elif issues:
        status = "invalid" if "meta_invalid" in issues or "tf_list_empty" in issues else "incomplete"
    else:
        status = "incomplete"

    return {
        "status": status,
        "per_tf_ready": per_tf_ready,
        "global_gt_ready": global_gt_ready,
        "provenance": _provenance_from_meta(meta),
        "issues": issues,
        "key_dir": key_dir,
    }


def audit_user_cache_root(
    cache_root: str,
    *,
    chip_bed: str,
    fimo_root: str,
    tf_list: str,
    exists: ExistsFn,
) -> dict[str, Any]:
    """Validate a user-supplied evaluate GT cache_root."""
    out: dict[str, Any] = {
        "user_cache_provided": bool(cache_root),
        "user_cache_ready": False,
        "status": "missing",
        "provenance": "legacy_or_unknown",
        "issues": [],
    }
    if not cache_root:
        out["issues"].append("cache_root_not_provided")
        return out
    if not _path_exists(cache_root, exists, want_file=False):
        out["status"] = "invalid"
        out["issues"].append("cache_root_missing")
        return out
    if not chip_bed or not fimo_root or not tf_list:
        out["status"] = "incomplete"
        out["issues"].append("inputs_incomplete_for_cache_probe")
        return out
    key_dir = user_motif_region_key_dir(
        cache_root, chip_bed=chip_bed, fimo_root=fimo_root, tf_list=tf_list,
    )
    global_bed = user_merged_gt_bed(
        cache_root, chip_bed=chip_bed, fimo_root=fimo_root, tf_list=tf_list,
    )
    probe = validate_motif_region_cache_dir(
        key_dir,
        tf_list,
        exists,
        chip_bed=chip_bed,
        fimo_root=fimo_root,
        require_global_bed=global_bed,
    )
    out.update(probe)
    out["user_cache_ready"] = probe["status"] == "ready"
    out["cache_key_dir"] = key_dir
    out["global_gt_bed"] = global_bed
    return out


def audit_evaluate_inputs(
    resolved: dict[str, str],
    exists: ExistsFn,
    *,
    cell_line: str | None,
    cfg: Config,
    user_supplied: dict[str, bool],
) -> dict[str, Any]:
    """Separate declared paths from on-disk readiness for evaluate GT planning."""
    chip = str(resolved.get("chip_bed") or "")
    tf = str(resolved.get("tf_list") or "")
    fimo = str(resolved.get("fimo_root") or "")
    declared = {
        "chip_bed": bool(chip),
        "tf_list": bool(tf),
        "fimo_root": bool(fimo),
    }
    missing: list[str] = []
    issues: list[str] = []
    chip_ok = _path_exists(chip, exists, want_file=True)
    tf_ok = _path_exists(tf, exists, want_file=True)
    fimo_ok = _fimo_root_minimally_usable(fimo, exists)
    if declared["chip_bed"] and not chip_ok:
        missing.append("chip_bed")
        issues.append("chip_bed_missing_or_empty")
    if declared["tf_list"] and not tf_ok:
        missing.append("tf_list")
        issues.append("tf_list_missing_or_empty")
    if declared["fimo_root"] and not fimo_ok:
        missing.append("fimo_root")
        issues.append("fimo_root_missing_or_not_usable")

    scope_ok = True
    if cell_line and user_supplied.get("chip_bed") and chip:
        expected = (cfg.chip_bed_map or {}).get(cell_line) or ""
        if expected and chip != expected:
            scope_ok = False
            issues.append(f"chip_bed_cell_line_mismatch:{cell_line}")

    inputs_exist = chip_ok and tf_ok and fimo_ok and scope_ok
    inputs_valid = inputs_exist
    inputs_ready = bool(declared["chip_bed"] and declared["tf_list"] and declared["fimo_root"]) and inputs_valid

    prepare_hints: list[str] = []
    if "chip_bed" in missing:
        prepare_hints.append("plan_chip_union_staging")
    if "fimo_root" in missing:
        prepare_hints.extend(["plan_fimo_cache_staging", "ensure_fimo"])
    if "tf_list" in missing:
        prepare_hints.append("ensure_cell_tf_list")

    return {
        "inputs_declared": declared,
        "inputs_exist": inputs_exist,
        "inputs_valid": inputs_valid,
        "inputs_ready": inputs_ready,
        "missing_resources": missing,
        "issues": issues,
        "scope_ok": scope_ok,
        "prepare_hints": prepare_hints,
    }


def cache_import_looks_complete(key_dir: str, tf_list: str, exists: ExistsFn) -> bool:
    probe = validate_motif_region_cache_dir(
        key_dir, tf_list, exists, require_global_bed="",
    )
    if probe.get("status") == "stale":
        return False
    return bool(probe.get("per_tf_ready"))


def resolve_evaluate_inputs(
    cfg: Config,
    *,
    cell_line: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    fimo_root: str | None = None,
    cache_root: str | None = None,
    chip_bed_user: bool = False,
    tf_list_user: bool = False,
    cache_root_user: bool = False,
    fimo_root_user: bool = False,
    exists: ExistsFn | None = None,
) -> dict[str, str]:
    """Resolve evaluate GT paths without downloading."""
    from .fs_owner import bind_exists

    ex = bind_exists(cfg, exists)
    cell = infer_cell_line(cfg, cell_line=cell_line, chip_bed=chip_bed)
    chip_res = chip_bed or (cfg.chip_bed_map.get(cell or "") if cell else "") or ""
    fimo_res = fimo_root or ""
    if not fimo_res and not fimo_root_user:
        canon = canonical_fimo_root(cfg)
        if canon and fimo_cache_ready(canon, ex):
            fimo_res = canon
    if not fimo_res:
        fimo_res = cfg.fimo_root or canonical_fimo_root(cfg) or ""
    tf_res = tf_list or ""
    if not tf_res and cell:
        staged = staged_tf_list_path(cfg, cell)
        if staged and ex(staged) and evaluate_gt_staging_confirmed(cfg) and not tf_list_user:
            tf_res = staged
        elif cell in (cfg.tf_list_by_cell_line or {}):
            tf_res = str(cfg.tf_list_by_cell_line[cell])
    cache_res = cache_root or ""
    if not cache_res and not cache_root_user:
        if evaluate_gt_staging_confirmed(cfg) and chip_res and fimo_res and tf_res:
            key_dir = linked_cache_key_dir(
                cfg, chip_bed=chip_res, fimo_root=fimo_res, tf_list=tf_res,
            )
            if cache_import_looks_complete(key_dir, tf_res, ex):
                cache_res = evaluate_cache_root(cfg)
    return {
        "cell_line": cell or "",
        "chip_bed": chip_res,
        "tf_list": tf_res,
        "fimo_root": fimo_res,
        "cache_root": cache_res,
    }


def plan_evaluate_ground_truth(
    cfg: Config,
    *,
    cell_line: str | None = None,
    chip_bed: str | None = None,
    tf_list: str | None = None,
    fimo_root: str | None = None,
    cache_root: str | None = None,
    chip_bed_user: bool = False,
    tf_list_user: bool = False,
    cache_root_user: bool = False,
    fimo_root_user: bool = False,
    exists: ExistsFn | None = None,
) -> dict[str, Any]:
    """Planning-phase GT checklist: user files vs staged Zenodo; optional download/import."""
    from .fs_owner import bind_exists

    ex = bind_exists(cfg, exists)
    resolved = resolve_evaluate_inputs(
        cfg,
        cell_line=cell_line,
        chip_bed=chip_bed,
        tf_list=tf_list,
        fimo_root=fimo_root,
        cache_root=cache_root,
        chip_bed_user=chip_bed_user,
        tf_list_user=tf_list_user,
        cache_root_user=cache_root_user,
        fimo_root_user=fimo_root_user,
        exists=ex,
    )
    cell = resolved["cell_line"] or infer_cell_line(cfg, cell_line=cell_line, chip_bed=chip_bed)
    fimo_gt = fimo_plan(
        cfg, fimo_root=fimo_root, fimo_root_user=fimo_root_user, exists=ex,
    )
    if fimo_gt.get("fimo_root") and not fimo_root_user:
        resolved["fimo_root"] = fimo_gt["fimo_root"]
    chip_plan = chip_union_plan(
        cfg,
        cell_line=cell,
        chip_bed=chip_bed,
        chip_bed_user=chip_bed_user,
        exists=ex,
    )
    if cell and chip_plan.get("resolved_chip_bed", {}).get(cell) and not chip_bed_user:
        resolved["chip_bed"] = chip_plan["resolved_chip_bed"][cell]
    user_supplied = {
        "chip_bed": bool(chip_bed_user and chip_bed),
        "tf_list": bool(tf_list_user and tf_list),
        "cache_root": bool(cache_root_user and cache_root),
        "fimo_root": bool(fimo_root_user and fimo_root),
    }
    recompute_options: list[dict[str, str]] = list(fimo_gt.get("recompute_options") or [])
    user_cache: dict[str, Any] = {"user_cache_provided": False, "user_cache_ready": False, "status": "missing"}
    if user_supplied["cache_root"] and cache_root:
        user_cache = audit_user_cache_root(
            cache_root,
            chip_bed=resolved.get("chip_bed", ""),
            fimo_root=resolved.get("fimo_root", ""),
            tf_list=resolved.get("tf_list", ""),
            exists=ex,
        )
    if not user_cache.get("user_cache_ready"):
        recompute_options.extend([
            {
                "id": "benchmark_build_gt_cache",
                "tool": "benchmark_caller",
                "note": (
                    "pipeline_mode='build-gt-cache', pipeline_args=['--cell-line', '<K562|GM12878>'], "
                    "use_pipeline=True when the live pipeline repo is configured. "
                    "Requires a ready benchmark dataset via benchmark_caller (not GT-only). "
                    "Prebuilds per-TF bound caches and merged global GT via vendor gt_cache."
                ),
            },
            {
                "id": "evaluate_lazy_gt_cache",
                "tool": "run_downstream",
                "note": (
                    "stage='evaluate' with chip_bed, fimo_root, tf_list, and cache_root in extra; "
                    "builds motif_region_bound + merged GT from paths (no full benchmark dataset)."
                ),
            },
        ])
    if user_cache.get("user_cache_ready"):
        inputs_audit = audit_evaluate_inputs(
            resolved, ex, cell_line=cell, cfg=cfg, user_supplied=user_supplied,
        )
        return {
            "ok": True,
            "source": "user_cache_root",
            "user_supplied": user_supplied,
            "user_cache": user_cache,
            "inputs": inputs_audit,
            "inputs_ready": bool(inputs_audit.get("inputs_ready")),
            "cache_ready": True,
            "resolved": resolved,
            "needs_confirmation": False,
            "download_offered": False,
            "import_needed": False,
            "recompute_options": recompute_options,
            "note": "Validated user cache_root; Reference Set download/import not offered.",
        }

    missing_archives: list[dict[str, Any]] = []
    archives = _archives(cfg)
    if not user_supplied["cache_root"]:
        for aid in ("tf_lists", "global_merged"):
            entry = archives.get(aid) or {}
            dest = str(entry.get("extract_to") or staging_dir(cfg))
            if dest and not ex(dest):
                missing_archives.append({"id": aid, **entry})
        if cell:
            per_aid = _PER_TF_ARCHIVE.get(cell)
            if per_aid:
                entry = archives.get(per_aid) or {}
                dest = str(entry.get("extract_to") or "")
                if dest and not ex(dest):
                    missing_archives.append({"id": per_aid, **entry})

    import_needed = False
    if cell and resolved["chip_bed"] and resolved["fimo_root"] and resolved["tf_list"]:
        key_dir = linked_cache_key_dir(
            cfg,
            chip_bed=resolved["chip_bed"],
            fimo_root=resolved["fimo_root"],
            tf_list=resolved["tf_list"],
        )
        import_needed = not cache_import_looks_complete(
            key_dir, resolved["tf_list"], ex,
        )

    chip_download = chip_plan.get("download_offered") and not chip_bed_user
    chip_import = chip_plan.get("import_needed") and not chip_bed_user
    fimo_download = fimo_gt.get("download_offered") and not fimo_root_user
    download_offered = (
        bool(missing_archives) or chip_download or fimo_download
    ) and not user_cache.get("user_cache_ready")
    needs_confirm = (
        download_offered or import_needed or chip_import or chip_plan.get("needs_confirmation")
        or fimo_gt.get("needs_confirmation")
    )
    staging_confirmed = evaluate_gt_staging_confirmed(cfg)

    next_steps: list[str] = []
    if fimo_download:
        next_steps.append(
            "Show fimo_plan.missing_archives (~8GB); or choose recompute_options.ensure_fimo; "
            "then stage_benchmark_fimo_cache(confirm_workdir=True, confirm_download=True)."
        )
    if chip_download:
        next_steps.append(
            "Show chip_union_plan.missing_archives; then stage_benchmark_chip_unions("
            "confirm_workdir=True, confirm_download=True)."
        )
    if chip_import:
        next_steps.append(
            "import_chip_union_beds(confirm_workdir=True, confirm_import=True, cell_lines=[...])."
        )
    if missing_archives:
        next_steps.append(
            "Show missing_archives to the user; after OK call "
            "stage_benchmark_reference_set(confirm_workdir=True, confirm_download=True, archives=[...])."
        )
    if import_needed and not user_cache.get("user_cache_ready"):
        next_steps.append(
            "After archives are present, call import_evaluate_reference_set_cache("
            "confirm_workdir=True, confirm_import=True, cell_line=...)."
        )
    if import_needed and staging_confirmed:
        next_steps.append("Then confirm_evaluate_gt_staging() before benchmark_caller / run_downstream(evaluate).")
    if not needs_confirm and resolved.get("cache_root"):
        next_steps.append("GT ready — pass resolved cache_root/tf_list into run_downstream extra or rely on wiring.")

    inputs_audit = audit_evaluate_inputs(
        resolved, ex, cell_line=cell, cfg=cfg, user_supplied=user_supplied,
    )
    inputs_ready = bool(inputs_audit.get("inputs_ready"))
    cache_ready = bool(user_cache.get("user_cache_ready")) or bool(
        resolved.get("cache_root") and not user_supplied.get("cache_root")
    )
    if user_supplied.get("cache_root") and user_cache.get("user_cache_provided"):
        cache_ready = bool(user_cache.get("user_cache_ready"))
    plan_ok = inputs_ready and (
        cache_ready
        or (not download_offered and not import_needed)
        or (staging_confirmed and not import_needed)
    )
    if needs_confirm and not staging_confirmed:
        plan_ok = False
    if user_supplied.get("cache_root") and not user_cache.get("user_cache_ready"):
        plan_ok = False

    return {
        "ok": plan_ok,
        "inputs": inputs_audit,
        "inputs_ready": inputs_ready,
        "cache_ready": cache_ready,
        "user_cache": user_cache,
        "needs_confirmation": needs_confirm and not staging_confirmed,
        "evaluate_gt_staging_confirmed": staging_confirmed,
        "user_supplied": user_supplied,
        "resolved": resolved,
        "fimo_plan": fimo_gt,
        "chip_union_plan": chip_plan,
        "recompute_options": recompute_options,
        "missing_archives": missing_archives,
        "missing_chip_archives": chip_plan.get("missing_archives") or [],
        "import_needed": import_needed,
        "chip_import_needed": chip_import,
        "download_offered": download_offered,
        "zenodo_token_env": (cfg.benchmark_reference_set or {}).get("zenodo_token_env", ""),
        "staging_dir": staging_dir(cfg),
        "evaluate_cache_root": evaluate_cache_root(cfg),
        "next_steps": next_steps,
        "note": (
            "Downloads belong in plan/stage (stage_benchmark_reference_set), not at evaluate. "
            "User-provided cache_root/chip_bed/tf_list skips Zenodo fetch."
        ),
    }


def apply_evaluate_ground_truth_defaults(cfg: Config, params: dict[str, str]) -> None:
    """Inject cache_root/tf_list/fimo_root for evaluate when user confirmed staging (no download)."""
    from .fs_owner import bind_exists

    resolved = resolve_evaluate_inputs(
        cfg,
        chip_bed=params.get("chip_bed") or "",
        tf_list=params.get("tf_list") or "",
        fimo_root=params.get("fimo_root") or "",
        exists=bind_exists(cfg, None),
    )
    if resolved.get("fimo_root") and not params.get("fimo_root"):
        params["fimo_root"] = resolved["fimo_root"]
    if params.get("cache_root"):
        return
    if resolved.get("cache_root"):
        params["cache_root"] = resolved["cache_root"]
    if resolved.get("tf_list") and not params.get("tf_list"):
        params["tf_list"] = resolved["tf_list"]


def import_bound_cache_command(
    cfg: Config,
    *,
    cell_line: str,
    chip_bed: str,
    fimo_root: str,
    tf_list: str,
    force: bool = False,
) -> str:
    script = f"{cfg.drivers_dir.rstrip('/')}/_lib/reference_set_import.py"
    per_dir = per_tf_staging_dir(cfg, cell_line)
    cache_root = evaluate_cache_root(cfg)
    cmd = (
        f"python3 {shlex.quote(script)} link "
        f"--per-tf-dir {shlex.quote(per_dir)} "
        f"--cache-root {shlex.quote(cache_root)} "
        f"--chip-bed {shlex.quote(chip_bed)} "
        f"--fimo-root {shlex.quote(fimo_root)} "
        f"--tf-list {shlex.quote(tf_list)}"
    )
    if force:
        cmd += " --force"
    return cmd
