"""Verify benchmark downloads (size / md5) on the execution host before prep."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .benchmark_data import (
    EXTRA_INPUT_KEYS,
    Resolved,
    _cache_basename,
    _expected_bytes,
    _expected_md5,
    _expected_sha256,
    _file_md5,
    _file_sha256,
    _lookup_spec,
    _record_local_checksums,
    _sidecar_checksums,
    _verify_file_integrity,
    resolve_dataset,
)
from .fs_owner import execution_mode


def _resolve_path_for_entry(
    entry: Any,
    *,
    data_dir: Path | None,
    exists_fn,
) -> str:
    if isinstance(entry, str):
        return entry if exists_fn(entry) else ""
    if not isinstance(entry, dict):
        return ""
    local = str(entry.get("local") or "").strip()
    if local and exists_fn(local):
        return local
    acc = str(entry.get("accession") or "").strip()
    url = str(entry.get("url") or "").strip()
    if data_dir and acc:
        cached = data_dir / _cache_basename(acc, url)
        if exists_fn(str(cached)):
            return str(cached)
    return ""


def _iter_file_specs(spec: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for key in ("bam", "bam_r2", "peaks", *EXTRA_INPUT_KEYS):
        raw = spec.get(key)
        if isinstance(raw, dict) and (raw.get("accession") or raw.get("url") or raw.get("local")):
            out.append((key, raw))
        elif isinstance(raw, str) and raw.strip():
            out.append((key, {"local": raw.strip()}))
    return out


def _probe_checksums(
    paths: list[str], executor, *, record: bool, remote: bool = False,
) -> dict[str, dict[str, str]]:
    """md5+sha256 (and any prior recorded values) for present files, in one batch.

    Uses the execution host when it can hash (SSH/local backend), otherwise local
    files. Keeps the recorded baseline in ``prior_md5``/``prior_sha256`` so a
    changed file can be told apart from an unchanged one.
    """
    out: dict[str, dict[str, str]] = {}
    if not paths:
        return out
    batch = getattr(executor, "record_checksums_many", None) if executor is not None else None
    if callable(batch):
        for path, row in (batch(list(paths), record=record) or {}).items():
            out[path] = row
        return out
    if remote:
        return out
    for path in paths:
        local = Path(path)
        if not local.is_file():
            continue
        prior = _sidecar_checksums(local)
        sums = _record_local_checksums(local, record=record)
        out[path] = {
            "md5": sums["md5"],
            "sha256": sums["sha256"],
            "prior_md5": prior.get("md5", ""),
            "prior_sha256": prior.get("sha256", ""),
        }
    return out


def _changed_since_recorded(label: str, row: dict[str, Any]) -> str:
    """Message when a file no longer matches its recorded sidecar, else ``""``."""
    changed = [
        algo for algo in ("md5", "sha256")
        if row.get(f"recorded_{algo}") and row.get(f"recorded_{algo}") != row.get(f"actual_{algo}")
    ]
    if not changed:
        return ""
    detail = ", ".join(
        f"{algo} {row[f'recorded_{algo}']} -> {row.get(f'actual_{algo}') or '?'}"
        for algo in changed
    )
    return f"{label}: file changed since its checksum was recorded ({detail})"


def _probe_checksum(path: str, algo: str, executor, *, remote: bool = False) -> str | None:
    """md5/sha256 of a file, locally or through the execution host."""
    if not remote:
        local = Path(path)
        if local.is_file():
            return _file_md5(local) if algo == "md5" else _file_sha256(local)
    if executor is not None:
        probe = getattr(executor, "file_md5" if algo == "md5" else "file_sha256", None)
        if callable(probe):
            return probe(path)
    return None


def inspect_dataset_downloads(
    cfg,
    dataset: str,
    *,
    exists: Mapping[str, bool] | None = None,
    executor=None,
    record_checksums: bool = False,
) -> dict[str, Any]:
    """Measure files on the execution host and compare to manifest size/md5.

    ``record_checksums`` also hashes files that declare no checksum and writes
    ``<file>.md5`` / ``<file>.sha256`` beside them on the execution host, so a
    later run can tell whether the file changed. That hashing reads every file in
    full, so it is opt-in (``verify_benchmark_download`` turns it on).
    """
    spec = _lookup_spec(cfg, dataset)
    if not spec:
        return {
            "ok": False,
            "dataset": dataset,
            "error": f"unknown dataset {dataset!r}",
            "complete": False,
            "files": [],
        }

    data_dir = Path(cfg.benchmark_data_dir) if getattr(cfg, "benchmark_data_dir", "") else None
    remote = execution_mode(cfg) == "ssh"

    if exists is None:
        def exists_fn(path: str) -> bool:
            if remote:
                return False
            return bool(path) and Path(path).is_file()
    elif callable(exists):
        exists_fn = exists  # type: ignore[assignment]
    else:
        mapping = exists

        def exists_fn(path: str, _m: Mapping[str, bool] = mapping) -> bool:
            if not path:
                return False
            if path in _m:
                return bool(_m[path])
            if remote:
                return False
            return Path(path).is_file()

    paths: list[str] = []
    labeled: list[tuple[str, str, dict[str, Any]]] = []
    for label, entry in _iter_file_specs(spec):
        path = _resolve_path_for_entry(entry, data_dir=data_dir, exists_fn=exists_fn)
        if not path and data_dir and isinstance(entry, dict):
            acc = entry.get("accession") or ""
            url = entry.get("url") or ""
            if acc or url:
                path = str(data_dir / _cache_basename(str(acc), str(url)))
        labeled.append((label, path, entry))
        if path:
            paths.append(path)
        if data_dir and isinstance(entry, dict):
            acc = entry.get("accession") or ""
            url = entry.get("url") or ""
            if acc or url:
                part = str(data_dir / (_cache_basename(str(acc), str(url)) + ".part"))
                paths.append(part)

    sizes: dict[str, int | None] = {}
    if executor is not None and paths:
        probe = getattr(executor, "paths_byte_size", None)
        if callable(probe):
            sizes = probe(paths)

    # Hash what we must verify, and (when asked) what we only need to record.
    need_checksum: list[str] = []
    for _label, path, entry in labeled:
        if not path or not exists_fn(path):
            continue
        if isinstance(entry, dict) and (_expected_md5(entry) or _expected_sha256(entry)):
            need_checksum.append(path)
        elif record_checksums:
            need_checksum.append(path)
    checksums = _probe_checksums(
        need_checksum, executor, record=record_checksums, remote=remote,
    )

    files: list[dict[str, Any]] = []
    issues: list[str] = []
    warnings: list[str] = []
    for label, path, entry in labeled:
        row: dict[str, Any] = {
            "label": label,
            "path": path,
            "accession": entry.get("accession") if isinstance(entry, dict) else None,
            "expected_bytes": _expected_bytes(entry) if isinstance(entry, dict) else None,
            "expected_md5": _expected_md5(entry) if isinstance(entry, dict) else "",
            "expected_sha256": _expected_sha256(entry) if isinstance(entry, dict) else "",
        }
        if isinstance(entry, dict) and not (row["expected_md5"] or row["expected_sha256"]):
            if entry.get("url") or entry.get("accession"):
                text = (
                    f"{label}: no md5/sha256 declared for "
                    f"{entry.get('accession') or entry.get('url')}; verified by size only"
                )
                row["checksum_warning"] = text
                if text not in warnings:
                    warnings.append(text)
        if not path or not exists_fn(path):
            row["status"] = "missing"
            row["size_bytes"] = None
            issues.append(f"{label}: file missing ({path or 'no path'})")
            files.append(row)
            continue

        size = sizes.get(path)
        if size is None and not remote and Path(path).is_file():
            size = Path(path).stat().st_size
        row["size_bytes"] = size

        part_path = f"{path}.part"
        if exists_fn(part_path) or (part_path in sizes and sizes.get(part_path)):
            row["status"] = "incomplete_transfer"
            issues.append(f"{label}: incomplete download ({part_path} present)")
            files.append(row)
            continue

        exp = row["expected_bytes"]
        if exp is not None and size is not None and int(size) != int(exp):
            row["status"] = "size_mismatch"
            issues.append(
                f"{label}: size {size} != expected {exp} bytes "
                f"({Path(path).name})"
            )
            files.append(row)
            continue

        if isinstance(entry, dict):
            exp_md5 = _expected_md5(entry)
            exp_sha = _expected_sha256(entry)
            probed = checksums.get(path) or {}
            actual_md5 = probed.get("md5") or ""
            actual_sha = probed.get("sha256") or ""
            if not actual_md5 and exp_md5 and len(exp_md5) == 32:
                actual_md5 = _probe_checksum(path, "md5", executor, remote=remote) or ""
            if not actual_sha and exp_sha and len(exp_sha) == 64:
                actual_sha = _probe_checksum(path, "sha256", executor, remote=remote) or ""
            if actual_md5:
                row["actual_md5"] = actual_md5
            if actual_sha:
                row["actual_sha256"] = actual_sha
            if probed.get("prior_md5"):
                row["recorded_md5"] = probed["prior_md5"]
            if probed.get("prior_sha256"):
                row["recorded_sha256"] = probed["prior_sha256"]

            if exp_md5 and len(exp_md5) == 32 and actual_md5 and actual_md5 != exp_md5:
                row["status"] = "checksum_mismatch"
                row["detail"] = f"md5 mismatch: expected {exp_md5}, got {actual_md5}"
                issues.append(f"{label}: {row['detail']}")
                files.append(row)
                continue
            if exp_sha and len(exp_sha) == 64 and actual_sha and actual_sha != exp_sha:
                row["status"] = "checksum_mismatch"
                row["detail"] = f"sha256 mismatch: expected {exp_sha}, got {actual_sha}"
                issues.append(f"{label}: {row['detail']}")
                files.append(row)
                continue
            if not remote and not exp_md5 and not exp_sha and Path(path).is_file():
                ok_int, err_int = _verify_file_integrity(
                    Path(path), entry, cfg=cfg, fetch_opts={"verify_md5": True},
                )
                if not ok_int:
                    row["status"] = "checksum_mismatch"
                    row["detail"] = err_int
                    issues.append(f"{label}: {err_int}")
                    files.append(row)
                    continue
            change = _changed_since_recorded(label, row)
            if change and change not in warnings:
                warnings.append(change)

        row["status"] = "ok"
        files.append(row)

    # Require at least one resolved input for datasets that declare downloads.
    resolved = resolve_dataset(
        cfg, dataset, fetch=False, exists=exists_fn,
        executor=executor if remote else None,
    )
    need_any = bool(_iter_file_specs(spec))
    have_input = bool(resolved.bam or resolved.peaks or resolved.extra)
    if need_any and not have_input:
        issues.append("no benchmark inputs resolved — fetch or stage files first")

    complete = not issues and (not need_any or have_input)
    return {
        "ok": complete,
        "dataset": dataset,
        "complete": complete,
        "files": files,
        "issues": issues,
        "warnings": warnings,
        "resolved": resolved.as_dict() if isinstance(resolved, Resolved) else {},
        "next": (
            "Re-download or replace truncated files, then verify_benchmark_download("
            f"dataset={dataset!r}, confirm_download_complete=True) after the user "
            "reviews sizes/checksums."
            if issues
            else "Show download_verification to the user, then verify_benchmark_download("
            f"dataset={dataset!r}, confirm_download_complete=True) before prep."
        ),
    }


def _recorded_summary(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Files whose md5/sha256 we now have on record (sidecar + digest)."""
    out: list[dict[str, Any]] = []
    for row in files:
        digest = row.get("actual_md5") or row.get("actual_sha256")
        if not digest:
            continue
        out.append({
            "label": row.get("label"),
            "path": row.get("path"),
            "md5": row.get("actual_md5") or "",
            "sha256": row.get("actual_sha256") or "",
            "sidecar_md5": f"{row.get('path')}.md5",
            "sidecar_sha256": f"{row.get('path')}.sha256",
            "changed_since_recorded": bool(
                row.get("recorded_md5") and row.get("recorded_md5") != row.get("actual_md5")
            ),
        })
    return out


def plan_download_verification(
    cfg,
    dataset: str,
    *,
    exists: Mapping[str, bool] | None = None,
    executor=None,
    confirm_download_complete: bool = False,
    record_checksums: bool = False,
) -> dict[str, Any]:
    audit = inspect_dataset_downloads(
        cfg, dataset, exists=exists, executor=executor, record_checksums=record_checksums,
    )
    base = {
        "stage": "benchmark_download",
        "dataset": dataset,
        "download_verification": audit,
        "files": audit.get("files") or [],
        "issues": audit.get("issues") or [],
        "warnings": audit.get("warnings") or [],
        "recorded_checksums": _recorded_summary(audit.get("files") or []),
    }
    if not audit.get("complete"):
        return {
            **base,
            "ok": False,
            "needs_confirmation": False,
            "confirmed": False,
            "error": "download incomplete or failed integrity checks",
            "next": audit.get("next"),
        }
    if not confirm_download_complete:
        return {
            **base,
            "ok": False,
            "needs_confirmation": True,
            "confirmed": False,
            "questions": [
                "Downloads passed size/checksum checks on the execution host. "
                "Confirm they are complete before deaminase_prep or other prep steps."
            ],
            "next": audit.get("next"),
        }
    return {
        **base,
        "ok": True,
        "needs_confirmation": False,
        "confirmed": True,
        "rationale": "User confirmed download integrity after automated verification.",
    }
