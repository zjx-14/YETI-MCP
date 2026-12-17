#!/usr/bin/env python3
"""
K562 ENCODE bulk ATAC → scPrinter seq2PRINT flow (PBMC bulk tutorial–equivalent).
Env: BULK_SEQ2PRINT_DIR, BULK_FRAGMENTS, BULK_REGIONS_BED, BULK_SAMPLE_NAME, BULK_THREADS, etc.
Optional tuning inside Apptainer: SCPRINTER_IMPORT_LOW_MEMORY, SCPRINTER_IMPORT_AUTO_DETECT_SHIFT,
SCPRINTER_IMPORT_PLUS_SHIFT, SCPRINTER_IMPORT_MINUS_SHIFT (see config.global.toml [tools.scprinter]).
``seq2print_train`` is launched via ``seq2print_train_spawn.py``, which forces
``DataLoader(..., num_workers=0)`` so Linux does not fork DataLoader workers after ``.cuda()``
(``CUDNN_STATUS_NOT_INITIALIZED``). Pure ``spawn`` was tried but BigWig handles are not picklable.
Opt out with ``SCPRINTER_SEQ2PRINT_USE_NATIVE_ENTRY=1``.
Optional: ``SCPRINTER_TORCH_CUDNN_V8_API_DISABLED=1`` → ``TORCH_CUDNN_V8_API_DISABLED``.
"""
from __future__ import annotations

import builtins
import csv
import gc
import inspect
import json
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# --- env defaults for offline / cache (match run_scprinter_test) ---
os.environ.setdefault("NUMBA_DISABLE_JIT_CACHE", "1")
os.environ.setdefault("NUMBA_CACHE_DIR", tempfile.gettempdir())
os.environ.setdefault("POOCH_ALLOW_UPDATES", "0")
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
if not hasattr(builtins, "long"):
    builtins.long = int


def _msg(*parts: object) -> None:
    print("[PY]", *parts, flush=True)


def _err(*parts: object) -> None:
    print("[PY] [Error]", *parts, file=sys.stderr, flush=True)


def _maxrss_kb() -> int:
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def _thread_kwargs_for_callable(func: object, threads: int) -> dict[str, int]:
    """If ``func`` accepts a parallelism keyword (e.g. n_jobs, threads), pass ``threads``.

    scPrinter versions differ; this avoids editing the library while using multi-core APIs when present.
    """
    try:
        sig = inspect.signature(func)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {}
    for key in ("n_jobs", "threads", "num_threads", "num_workers"):
        p = sig.parameters.get(key)
        if p is None:
            continue
        if p.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return {key: threads}
    return {}


def import_fragments_kw_from_env(scp_module: object) -> dict[str, Any]:
    """Build kwargs for ``scp.pp.import_fragments`` from optional SCPRINTER_IMPORT_* env vars.

    Filters by runtime signature so older/newer scPrinter builds skip unsupported keys.
    """
    kw: dict[str, Any] = {}
    raw_lm = os.environ.get("SCPRINTER_IMPORT_LOW_MEMORY", "").strip().lower()
    if raw_lm in ("1", "true", "yes", "on"):
        kw["low_memory"] = True
    elif raw_lm in ("0", "false", "no", "off"):
        kw["low_memory"] = False
    else:
        kw["low_memory"] = False

    ads = os.environ.get("SCPRINTER_IMPORT_AUTO_DETECT_SHIFT", "").strip()
    if ads:
        lo = ads.lower()
        if lo in ("0", "false", "no", "off"):
            kw["auto_detect_shift"] = False
        elif lo in ("1", "true", "yes", "on"):
            kw["auto_detect_shift"] = True

    for pname, ename in (
        ("plus_shift", "SCPRINTER_IMPORT_PLUS_SHIFT"),
        ("minus_shift", "SCPRINTER_IMPORT_MINUS_SHIFT"),
    ):
        raw = os.environ.get(ename, "").strip()
        if raw:
            try:
                kw[pname] = int(raw)
            except ValueError:
                _msg(f"[warn] ignoring invalid int {ename}={raw!r}")

    try:
        pp = getattr(scp_module, "pp", None)
        imp = getattr(pp, "import_fragments", None) if pp is not None else None
        if imp is None:
            return kw
        sig = inspect.signature(imp)
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return kw
        return {k: v for k, v in kw.items() if k in params}
    except (TypeError, ValueError, AttributeError):
        return kw


@contextmanager
def step_timer(name: str):
    _msg(f"[Step {name}] starting (maxrss_kb={_maxrss_kb()})")
    t0 = time.perf_counter()
    try:
        yield
    except Exception as exc:
        _err(f"Step {name} failed: {exc}")
        raise
    dt = time.perf_counter() - t0
    _msg(f"[Done] Step {name} finished — elapsed={dt:.2f}s maxrss_kb={_maxrss_kb()}")


def _torch_cuda_banner(where: str) -> None:
    """Log CUDA via a short-lived Python subprocess so this process avoids extra CUDA init.

    scPrinter steps before ``seq2print_train`` may already load PyTorch; probing in a fork-exec
    child keeps the check from touching the primary runtime, which helps when the parent later
    spawns ``seq2print_train`` on the same Slurm-allocated device.
    """
    try:
        out = subprocess.check_output(
            [
                sys.executable,
                "-c",
                "import torch; "
                "print(int(torch.cuda.is_available())); "
                "print(torch.cuda.device_count()); "
                "print(torch.cuda.get_device_name(0) if torch.cuda.is_available() else '')",
            ],
            text=True,
            timeout=120,
            env=os.environ.copy(),
        )
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    except Exception as exc:
        _err(f"[GPU] {where}: torch probe subprocess failed: {exc}")
        return
    if len(lines) < 3:
        _err(f"[GPU] {where}: unexpected probe output: {out!r}")
        return
    ok_s, dc_s, name = lines[0], lines[1], lines[2]
    try:
        ok_b = bool(int(ok_s))
    except ValueError:
        ok_b = ok_s.lower() in ("1", "true", "yes")
    _msg(
        f"[GPU] {where}: torch.cuda.is_available()={ok_b}",
        f"device_count={dc_s}",
        f"device0={name!r}",
    )


def release_torch_cuda_cache_if_loaded() -> None:
    """Best-effort: return cached device memory before ``seq2print_train`` starts a new cuDNN context.

    The encode driver runs scPrinter (same Python process) before spawning ``seq2print_train``.
    Holding allocator caches on the same GPU as training has triggered ``CUDNN_STATUS_NOT_INITIALIZED``
    on shared nodes when the train subprocess first hits ``conv1d``.
    """
    gc.collect()
    try:
        import torch
    except ImportError:
        return
    if not torch.cuda.is_available():
        return
    try:
        torch.cuda.synchronize()
        torch.cuda.empty_cache()
        if hasattr(torch.cuda, "ipc_collect"):
            torch.cuda.ipc_collect()
    except Exception as exc:
        _msg("[GPU] release_torch_cuda_cache_if_loaded (non-fatal):", exc)


def env_flag(name: str, *, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def bulk_train_prereqs_ready(
    work_dir: Path, sample: str, fold: int, model_prefix: str
) -> tuple[bool, list[str]]:
    """Artifacts from bulk 4.1–4.4 required before 4.5 ``seq2print_train``."""
    missing: list[str] = []
    h5ad = work_dir / f"{sample}_bulk_scprinter.h5ad"
    cfg = work_dir / "configs" / f"{model_prefix}.JSON"
    for label, p in (
        ("h5ad", h5ad),
        ("seq_model_config", cfg),
    ):
        if not p.is_file() or p.stat().st_size == 0:
            missing.append(f"{label}: {p}")
    bw_files = sorted(work_dir.glob("**/*.bw")) + sorted(work_dir.glob("**/*.bigWig"))
    if not bw_files:
        missing.append(f"sync_footprints: no .bw/.bigWig under {work_dir}")
    return len(missing) == 0, missing


def bulk_tfbs_prereqs_ready(
    work_dir: Path, sample: str, fold: int, model_prefix: str
) -> tuple[bool, list[str]]:
    """Artifacts from bulk 4.1–4.5 required before 4.6 ``seq_tfbs_seq2print``."""
    ok, missing = bulk_train_prereqs_ready(work_dir, sample, fold, model_prefix)
    model_dir = work_dir / "model"
    if not model_dir.is_dir():
        missing.append(f"model_dir: {model_dir}")
        return False, missing
    try:
        pt = find_newest_model(model_dir, model_prefix)
        if not pt.is_file() or pt.stat().st_size == 0:
            missing.append(f"trained_model: {pt}")
    except FileNotFoundError:
        missing.append(f"trained_model: no .pt with prefix {model_prefix!r} under {model_dir}")
    return len(missing) == 0, missing


def sc_train_prereqs_ready(work_dir: Path, sample: str, fold: int) -> tuple[bool, list[str]]:
    """Artifacts from sc.1–sc.4 required before sc.5 (single_cell encode)."""
    missing: list[str] = []
    h5ad = work_dir / f"{sample}_scprinter.h5ad"
    cleaned = work_dir / "seq2print_cleaned_narrowPeak.bed"
    cfg = work_dir / "configs" / f"{sample}_sc_fold{fold}.JSON"
    for label, p in (
        ("h5ad", h5ad),
        ("peaks_bed", cleaned),
        ("seq_model_config", cfg),
    ):
        if not p.is_file() or p.stat().st_size == 0:
            missing.append(f"{label}: {p}")
    return len(missing) == 0, missing


def sc_tfbs_prereqs_ready(
    work_dir: Path, sample: str, fold: int, model_prefix: str
) -> tuple[bool, list[str]]:
    """Artifacts from sc.1–sc.5 required before sc.6 (trained seq2print .pt + config)."""
    _ok, missing = sc_train_prereqs_ready(work_dir, sample, fold)
    model_dir = work_dir / "model"
    if not model_dir.is_dir():
        missing.append(f"model_dir: {model_dir}")
        return False, missing
    try:
        pt = find_newest_model(model_dir, model_prefix)
        if not pt.is_file() or pt.stat().st_size == 0:
            missing.append(f"trained_model: {pt}")
    except FileNotFoundError:
        missing.append(
            f"trained_model: no .pt with prefix {model_prefix!r} under {model_dir}"
        )
    return len(missing) == 0, missing


def seq2print_attr_bigwigs(model_path: Path | str, save_key: str) -> tuple[Path, Path]:
    """Paths to count/footprint attribution bigWigs under ``{model}_{save_key}/``."""
    attr_dir = Path(f"{model_path}_{save_key}")
    return (
        attr_dir / "attr.count.shap_hypo_0_.0.85.bigwig",
        attr_dir / "attr.just_sum.shap_hypo_0-30_.0.85.bigwig",
    )


def sc_tfbs_only_prereqs_ready(
    work_dir: Path,
    sample: str,
    fold: int,
    model_prefix: str,
    save_key: str,
) -> tuple[bool, list[str]]:
    """Artifacts required to rerun only ``seq2print_tfbs`` (skip attr regeneration)."""
    ok, missing = sc_tfbs_prereqs_ready(work_dir, sample, fold, model_prefix)
    if not ok:
        return ok, missing
    model_pt = find_newest_model(work_dir / "model", model_prefix)
    count_bw, foot_bw = seq2print_attr_bigwigs(model_pt, save_key)
    for label, p in (
        ("seq_attr_count_bigwig", count_bw),
        ("seq_attr_footprint_bigwig", foot_bw),
    ):
        if not p.is_file() or p.stat().st_size == 0:
            missing.append(f"{label}: {p}")
    return len(missing) == 0, missing


def expected_tfbs_bigwigs(work_dir: Path, save_group_names: list[str]) -> list[Path]:
    return [work_dir / f"{name}_TFBS.bigwig" for name in save_group_names]


def _verify_tfbs_bigwigs(work_dir: Path, save_group_names: list[str]) -> None:
    missing: list[str] = []
    for p in expected_tfbs_bigwigs(work_dir, save_group_names):
        if not p.is_file() or p.stat().st_size == 0:
            missing.append(str(p))
    if missing:
        raise RuntimeError(
            "seq2print_tfbs did not produce expected TFBS bigWigs: " + "; ".join(missing)
        )


def _seq2print_train_env() -> dict[str, str]:
    env = os.environ.copy()
    # seq2print_train_spawn defaults SCPRINTER_DISABLE_CUDNN=1; forward explicitly for subprocess.
    if "SCPRINTER_DISABLE_CUDNN" not in env:
        env["SCPRINTER_DISABLE_CUDNN"] = "1"
    raw_v8 = (os.environ.get("SCPRINTER_TORCH_CUDNN_V8_API_DISABLED") or "").strip().lower()
    if raw_v8 in ("1", "true", "yes", "on"):
        env["TORCH_CUDNN_V8_API_DISABLED"] = "1"
    cmax = (os.environ.get("SCPRINTER_CUDA_DEVICE_MAX_CONNECTIONS") or "").strip()
    if cmax:
        env["CUDA_DEVICE_MAX_CONNECTIONS"] = cmax
    return env


def run_seq2print_train(train_cmd: list[str], work_dir: Path) -> None:
    from scprinter_cli_wrappers import TRAIN_SPAWN, use_native_entry

    release_torch_cuda_cache_if_loaded()
    env = _seq2print_train_env()
    cmd = list(train_cmd)
    if (
        not use_native_entry()
        and len(cmd) >= 1
        and cmd[0] == "seq2print_train"
        and TRAIN_SPAWN.is_file()
    ):
        cmd = [sys.executable, str(TRAIN_SPAWN)] + cmd[1:]
        _msg(
            "[train] using wrapper:",
            TRAIN_SPAWN.name,
            "(DataLoader num_workers=0; cuDNN off by default)",
        )
    _msg("Running:", " ".join(cmd))
    subprocess.run(
        cmd,
        check=True,
        cwd=str(work_dir),
        env=env,
        start_new_session=True,
    )


def run_seq_tfbs_seq2print(
    scp_module: object,
    *,
    printer: object,
    region_path: str,
    gpus: list[int],
    model_path: Path | str,
    config_path: Path,
    group_names: list[str],
    save_key: str,
    work_dir: Path,
    tfbs_only: bool = False,
) -> None:
    """Run ``seq_tfbs_seq2print`` with cuDNN-safe spawn wrappers for attr + tfbs subprocesses."""
    from scprinter_cli_wrappers import (
        ATTR_SPAWN,
        TFBS_SPAWN,
        apply_torch_cudnn_workarounds,
        patch_evaluation_model_main_subprocess,
        patch_subprocess_seq2print_clis,
    )

    apply_torch_cudnn_workarounds()
    release_torch_cuda_cache_if_loaded()

    seq_attr_count: list[str] | None = None
    seq_attr_footprint: list[str] | None = None
    overwrite_seqattr = True
    if tfbs_only:
        count_bw, foot_bw = seq2print_attr_bigwigs(model_path, save_key)
        seq_attr_count = [str(count_bw)]
        seq_attr_footprint = [str(foot_bw)]
        overwrite_seqattr = False

    save_group_names = [str(x) for x in group_names]

    with (
        patch_evaluation_model_main_subprocess(),
        patch_subprocess_seq2print_clis(),
    ):
        with open(config_path, "r") as fh:
            lora_cfg = json.load(fh)
        mode = "tfbs-only" if tfbs_only else "full sc.6"
        _msg(
            "[tfbs] seq_tfbs_seq2print",
            f"({mode}; attr->{ATTR_SPAWN.name}; tfbs->{TFBS_SPAWN.name}; cuDNN off)",
            f"model={model_path}",
        )
        scp_module.tl.seq_tfbs_seq2print(
            seq_attr_count=seq_attr_count,
            seq_attr_footprint=seq_attr_footprint,
            genome=printer.genome,
            region_path=region_path,
            gpus=gpus,
            model_type="seq2print",
            model_path=str(model_path),
            lora_config=lora_cfg,
            group_names=group_names,
            verbose=False,
            launch=True,
            return_adata=False,
            overwrite_seqattr=overwrite_seqattr,
            post_normalize=True,
            save_key=save_key,
            save_path=str(work_dir),
        )

    _verify_tfbs_bigwigs(work_dir, save_group_names)


class _GpuUtilSampler:
    """Poll nvidia-smi while seq2print_train + seq_tfbs_seq2print run."""

    def __init__(self, log_path: Path, interval_sec: float) -> None:
        self.log_path = log_path
        self.interval_sec = max(5.0, float(interval_sec))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.max_util_pct = 0.0
        self._t0 = 0.0

    def start(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.log_path, "w", encoding="utf-8") as fh:
            fh.write("# ts_epoch\tutil_pct\tmem_used_mib\tmem_total_mib\ttemp_c\n")
        self._t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> tuple[float, float]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval_sec + 20.0)
        wall = time.monotonic() - self._t0
        return wall, self.max_util_pct

    def _run(self) -> None:
        while not self._stop.wait(self.interval_sec):
            try:
                out = subprocess.check_output(
                    [
                        "nvidia-smi",
                        "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
                        "--format=csv,noheader,nounits",
                    ],
                    text=True,
                    timeout=45,
                )
            except (
                subprocess.CalledProcessError,
                subprocess.TimeoutExpired,
                FileNotFoundError,
            ) as exc:
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"{time.time():.3f}\tERROR\t{exc}\n")
                continue
            ts = time.time()
            for line in out.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 4:
                    continue
                u_s, mu_s, mt_s, tt_s = parts[0], parts[1], parts[2], parts[3]
                try:
                    u = float(u_s)
                except ValueError:
                    continue
                if u > self.max_util_pct:
                    self.max_util_pct = u
                with open(self.log_path, "a", encoding="utf-8") as fh:
                    fh.write(f"{ts:.3f}\t{u}\t{mu_s}\t{mt_s}\t{tt_s}\n")


def _enforce_gpu_util(wall_sec: float, max_util: float, *, label: str) -> None:
    flag = (os.environ.get("SCPRINTER_REQUIRE_GPU_UTIL") or "1").strip().lower()
    if flag in ("0", "false", "no", "off"):
        _msg(f"[GPU] utilization enforcement disabled (SCPRINTER_REQUIRE_GPU_UTIL={flag!r})")
        return
    try:
        min_sec = float(os.environ.get("SCPRINTER_GPU_UTIL_MIN_SEC", "180"))
    except ValueError:
        min_sec = 180.0
    try:
        min_pct = float(os.environ.get("SCPRINTER_GPU_UTIL_MIN_PCT", "3"))
    except ValueError:
        min_pct = 3.0
    if wall_sec + 1e-6 < min_sec:
        _msg(
            f"[GPU] {label}: wall_sec={wall_sec:.1f} < min_sec={min_sec:.0f}; "
            "skip peak-util check (short phase or sparse samples)"
        )
        return
    if max_util + 1e-6 < min_pct:
        _err(
            f"[GPU] FAIL: during {label}, peak GPU util was {max_util:.1f}% "
            f"(< {min_pct:.1f}%) over {wall_sec:.1f}s"
        )
        _err(
            "[GPU] seq2print_train / seq_tfbs_seq2print likely ran without meaningful GPU load; "
            "fix Slurm GPU binding / CUDA, then resubmit."
        )
        sys.exit(3)
    _msg(
        f"[GPU] OK {label}: peak_util={max_util:.1f}% wall={wall_sec:.1f}s "
        f"(threshold min_sec={min_sec:.0f} min_pct={min_pct:.1f})"
    )


def _is_gzip_file(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(2) == b"\x1f\x8b"
    except OSError:
        return False


def resolve_genome_paths_under_sprinter_data(genome: object, cache: str) -> None:
    """Genome uses fa/gff/bias basenames; fetch_* checks os.path.exists on that path (cwd-relative).

    After chdir(seq2print), cache files under SCPRINTER_DATA are missed and pooch hits the network.
    Host Step 2.2 materializes ``gencode_v41_GRCh38.{fa,gff3}.gz`` under the run cache — always prefer
    those absolute paths when present, **even if** the library left absolute ``gencode*.gtf`` paths from
    config (plaintext), which otherwise leads to ``gzip.BadGzipFile: b'##'`` inside gffutils.
    """
    if not cache:
        return
    cache_abs = os.path.abspath(cache)
    for attr, base in (
        ("fa_file", "gencode_v41_GRCh38.fa.gz"),
        ("gff_file", "gencode_v41_GRCh38.gff3.gz"),
        ("bias_file", "hg38_bias_v2.h5"),
    ):
        candidate = os.path.join(cache_abs, base)
        if not os.path.exists(candidate):
            continue
        if attr == "gff_file" and not _is_gzip_file(candidate):
            _err(
                f"[genome] {candidate} is not gzip (expected Step 2.2 bgzip) — "
                "remove plaintext/symlink mistake under scprinter_cache"
            )
            continue
        if attr == "fa_file" and not _is_gzip_file(candidate):
            _err(
                f"[genome] {candidate} is not gzip — fix scprinter_cache FASTA before import/train"
            )
            continue
        setattr(genome, attr, candidate)
    for attr in ("blacklist_file",):
        try:
            val = getattr(genome, attr, None)
        except Exception:
            continue
        if val is None:
            continue
        s = str(val)
        if os.path.isabs(s):
            continue
        setattr(genome, attr, os.path.join(cache_abs, os.path.basename(s)))


def seed_sprinter_cache_from_shared_dir() -> None:
    """Symlink missing filenames from SCPRINTER_SEED_CACHE_DIR into SCPRINTER_DATA (pooch uses the latter)."""
    shared = (os.environ.get("SCPRINTER_SEED_CACHE_DIR") or "").strip()
    primary = (os.environ.get("SCPRINTER_DATA") or "").strip()
    if not shared or not primary or not os.path.isdir(shared):
        return
    added = 0
    for name in sorted(os.listdir(shared)):
        if name.startswith("."):
            continue
        src = os.path.join(shared, name)
        if os.path.isdir(src) and not os.path.islink(src):
            continue
        dst = os.path.join(primary, name)
        if os.path.exists(dst):
            continue
        try:
            os.symlink(os.path.realpath(src), dst)
            added += 1
        except OSError as exc:
            _err(f"seed cache symlink failed {src} -> {dst}: {exc}")
    if added:
        _msg(f"seed_sprinter_cache: {added} symlink(s) {shared} -> {primary}")


def ensure_seq2print_train_cwd_has_pooch_genome(work_dir: Path) -> None:
    """``seq2print_train`` runs with ``cwd=work_dir``. Pooch uses basenames under cwd and under ``SCPRINTER_DATA``.

    Symlink reference names from the run ``scprinter_cache`` (``SCPRINTER_DATA``) into ``work_dir`` so train does
    not try to download from EBI (often blocked on compute nodes)."""
    cache = (os.environ.get("SCPRINTER_DATA") or "").strip()
    if not cache:
        return
    for name in ("GRCh38.primary_assembly.genome.fa.gz", "gencode_v41_GRCh38.fa.gz"):
        src = Path(cache) / name
        dst = work_dir / name
        if not (src.is_file() or src.is_symlink()):
            continue
        if dst.is_symlink():
            dst.unlink(missing_ok=True)
        elif dst.exists():
            continue
        try:
            dst.symlink_to(src.resolve())
            _msg("[train-prep] symlink", name, "->", str(dst), "for seq2print_train cwd")
        except OSError as exc:
            _err(f"[train-prep] could not symlink {name} into {work_dir}: {exc}")


def probe_dependencies(*, require_cache: bool) -> list[str]:
    missing: list[str] = []
    for exe in ("seq2print_train", "seq2print_attr"):
        if not shutil.which(exe):
            missing.append(f"executable not in PATH: {exe}")
    if require_cache:
        cache = os.environ.get("SCPRINTER_DATA", "")
        if cache:
            seed_sprinter_cache_from_shared_dir()
    try:
        import scprinter as _scp  # noqa: F401
    except Exception as exc:
        missing.append(f"import scprinter: {exc}")
    try:
        import snapatac2 as _snap  # noqa: F401
    except Exception as exc:
        missing.append(f"import snapatac2: {exc}")
    if require_cache:
        cache = os.environ.get("SCPRINTER_DATA", "")
        if cache:
            required = [
                "TFBS_model_py.pt",
                "nucleosome_model_py.pt",
                "dispersion_model_py.h5",
                "hg38_bias_v2.h5",
                "gencode_v41_GRCh38.fa.gz",
                "gencode_v41_GRCh38.gff3.gz",
            ]
            for fn in required:
                cpath = os.path.join(cache, fn)
                if not os.path.exists(cpath):
                    hint = ""
                    if fn == "hg38_bias_v2.h5":
                        hint = " (not in SIF: host Step 2.1b download or hg38_bias_v2_source in config)"
                    missing.append(f"cache file missing: {cpath}{hint}")
    return missing


def parse_gpus() -> list[int]:
    raw = os.environ.get("CUDA_VISIBLE_DEVICES", os.environ.get("BULK_GPU_DEVICE", "0"))
    out: list[int] = []
    for part in raw.replace(" ", "").split(","):
        if not part:
            continue
        out.append(int(part))
    return out if out else [0]


def find_newest_model(model_dir: Path, prefix: str) -> Path:
    cands = list(model_dir.glob(f"{prefix}*.pt"))
    if not cands:
        cands = list(model_dir.glob("*.pt"))
    if not cands:
        raise FileNotFoundError(f"No .pt model under {model_dir}")
    cands.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return cands[0]


def write_posthoc_manifest(work_dir: Path, sample: str) -> Path:
    """Not a scPrinter export — inventory of footprint-related artifacts for traceability."""
    manifest = work_dir / f"{sample}_footprint_artifacts_manifest.posthoc.tsv"
    rows: list[tuple[str, str]] = []
    for pat in ("**/*.bw", "**/*.bigWig", "**/*.npz", "**/*shap*.npz"):
        for p in work_dir.glob(pat):
            rows.append((pat, str(p.resolve())))
    rows.sort(key=lambda x: x[1])
    with open(manifest, "w", newline="") as fh:
        fh.write(
            "# POSTHOC_MANIFEST: not_part_of_scprinter_tooling; inventory_only\n"
        )
        w = csv.writer(fh, delimiter="\t")
        w.writerow(["pattern", "path"])
        for row in rows:
            w.writerow(row)
    _msg(f"Wrote post-hoc artifact manifest: {manifest}")
    return manifest


def main() -> None:
    if "--probe-only" in sys.argv:
        miss = probe_dependencies(require_cache=False)
        if miss:
            _err("Dependency probe failed:")
            for m in miss:
                _err(" ", m)
            sys.exit(1)
        _msg("[Done] probe-only OK")
        return

    work_dir = Path(os.environ["BULK_SEQ2PRINT_DIR"]).resolve()
    frags = Path(os.environ["BULK_FRAGMENTS"]).resolve()
    regions_bed = Path(os.environ["BULK_REGIONS_BED"]).resolve()
    sample = os.environ["BULK_SAMPLE_NAME"]
    threads = int(os.environ.get("BULK_THREADS", "8"))
    project = os.environ.get("BULK_SEQ2PRINT_PROJECT", "scPrinter_seq_bulk")
    use_wandb = os.environ.get("BULK_USE_WANDB", "0") not in ("0", "", "false", "False")
    gpus = parse_gpus()

    os.chdir(work_dir)
    _msg(
        "inputs:",
        f"work_dir={work_dir}",
        f"fragments={frags}",
        f"regions={regions_bed}",
        f"sample={sample}",
        f"threads={threads}",
        f"gpus={gpus}",
        f"project={project}",
    )

    miss = probe_dependencies(require_cache=True)
    if miss:
        _err("Missing deps / cache:")
        for m in miss:
            _err(" ", m)
        sys.exit(1)

    import scprinter as scp

    _cache = os.environ.get("SCPRINTER_DATA", "").strip()
    if _cache:
        resolve_genome_paths_under_sprinter_data(scp.genome.hg38, _cache)

    h5ad_path = work_dir / f"{sample}_bulk_scprinter.h5ad"
    fold = 0
    model_prefix = f"{sample}_ENCODE_bulk_fold{fold}"
    config_path = work_dir / "configs" / f"{model_prefix}.JSON"

    stop_after = (os.environ.get("SCPRINTER_ENCODE_STOP_AFTER") or "").strip().lower()
    stop_after_seq_model = stop_after in ("seq_model_config", "4.4", "seq_model")

    skip_to_tfbs_only = env_flag("SCPRINTER_SKIP_TO_TFBS_ONLY")
    skip_to_tfbs = env_flag("SCPRINTER_SKIP_TO_TFBS") and not skip_to_tfbs_only
    skip_to_train = (
        env_flag("SCPRINTER_SKIP_TO_TRAIN") and not skip_to_tfbs and not skip_to_tfbs_only
    )
    save_key = f"{sample}_ENCODE_bulk"
    model_pt: Path | None = None
    printer: Any = None

    if skip_to_tfbs_only:
        ok, missing = sc_tfbs_only_prereqs_ready(
            work_dir, sample, fold, model_prefix, save_key
        )
        if not ok:
            _err("SCPRINTER_SKIP_TO_TFBS_ONLY=1 but prerequisites missing:")
            for m in missing:
                _err(" ", m)
            sys.exit(1)
        model_pt = find_newest_model(work_dir / "model", model_prefix)
        _msg(
            "[skip] SCPRINTER_SKIP_TO_TFBS_ONLY: reusing attr bigWigs; running seq2print_tfbs only",
            f"model={model_pt}",
        )
        printer = scp.load_printer(str(h5ad_path), scp.genome.hg38)
    elif skip_to_tfbs:
        ok, missing = bulk_tfbs_prereqs_ready(work_dir, sample, fold, model_prefix)
        if not ok:
            _err("SCPRINTER_SKIP_TO_TFBS=1 but prerequisites missing:")
            for m in missing:
                _err(" ", m)
            sys.exit(1)
        model_pt = find_newest_model(work_dir / "model", model_prefix)
        _msg(
            "[skip] SCPRINTER_SKIP_TO_TFBS: reusing bulk 4.1–4.5 outputs; starting at 4.6",
            f"h5ad={h5ad_path}",
            f"config={config_path}",
            f"model={model_pt}",
        )
        printer = scp.load_printer(str(h5ad_path), scp.genome.hg38)
    elif skip_to_train:
        ok, missing = bulk_train_prereqs_ready(work_dir, sample, fold, model_prefix)
        if not ok:
            _err("SCPRINTER_SKIP_TO_TRAIN=1 but prerequisites missing:")
            for m in missing:
                _err(" ", m)
            sys.exit(1)
        _msg(
            "[skip] SCPRINTER_SKIP_TO_TRAIN: reusing bulk 4.1–4.4 outputs; starting at 4.5",
            f"h5ad={h5ad_path}",
            f"config={config_path}",
        )
        printer = scp.load_printer(str(h5ad_path), scp.genome.hg38)

    if not skip_to_tfbs_only and not skip_to_tfbs and not skip_to_train:
        # --- 4.1 import_fragments (tutorial bulk parameters) ---
        with step_timer("4.1 import_fragments"):
            _if_kw = _thread_kwargs_for_callable(scp.pp.import_fragments, threads)
            if _if_kw:
                _msg(f"[threads] import_fragments extra kwargs: {_if_kw}")
            _frag_kw = import_fragments_kw_from_env(scp)
            printer = scp.pp.import_fragments(
                path_to_frags=[str(frags)],
                barcodes=[None],
                savename=str(h5ad_path),
                genome=scp.genome.hg38,
                min_num_fragments=int(os.environ.get("SCPRINTER_MIN_FRAGMENTS", "1000")),
                min_tsse=int(os.environ.get("SCPRINTER_MIN_TSSE", "7")),
                sorted_by_barcode=False,
                **_frag_kw,
                **_if_kw,
            )

        # --- 4.2 obs names ---
        with step_timer("4.2 rename barcodes / obs_names"):
            printer.insertion_file.obs_names = [sample]

        # --- 4.3 sync_footprints ---
        with step_timer("4.3 sync_footprints (Tn5 insertion BigWigs)"):
            _sf_kw = _thread_kwargs_for_callable(scp.pp.sync_footprints, threads)
            if _sf_kw:
                _msg(f"[threads] sync_footprints extra kwargs: {_sf_kw}")
            scp.pp.sync_footprints(
                printer,
                [[sample]],
                [sample],
                **_sf_kw,
            )
        bw_files = sorted(work_dir.glob("**/*.bw")) + sorted(work_dir.glob("**/*.bigWig"))
        if bw_files:
            _msg("Native multiscale / insertion BigWig-like outputs (first 20):")
            for p in bw_files[:20]:
                _msg("  ", str(p))
            if len(bw_files) > 20:
                _msg(f"  ... and {len(bw_files) - 20} more")
        else:
            _msg("No .bw/.bigWig found under work_dir yet (check scPrinter version paths).")

        # --- 4.4 seq_model_config ---
        with step_timer("4.4 seq_model_config"):
            region_path = str(regions_bed)
            n_reg = int(
                subprocess.check_output(["wc", "-l", region_path], text=True).split()[0]
            )
            _msg("region_path (all peaks):", region_path, "n_lines=", n_reg)
            _smc_kw = _thread_kwargs_for_callable(scp.tl.seq_model_config, threads)
            if _smc_kw:
                _msg(f"[threads] seq_model_config extra kwargs: {_smc_kw}")
            scp.tl.seq_model_config(
                printer,
                region_path=region_path,
                cell_grouping=[sample],
                group_names=sample,
                genome=printer.genome,
                fold=fold,
                overwrite_bigwig=False,
                model_name=model_prefix,
                additional_config={
                    "notes": "K562_ENCODE_bulk_pipeline",
                    "tags": ["K562_ENCODE", sample, f"fold{fold}"],
                    **({"epochs": int(os.environ["SCPRINTER_TRAIN_EPOCHS"])}
                       if os.environ.get("SCPRINTER_TRAIN_EPOCHS") else {}),
                },
                path_swap=(str(work_dir), ""),
                config_save_path=str(config_path),
                **_smc_kw,
            )

    if stop_after_seq_model:
        _msg(
            "[stop] SCPRINTER_ENCODE_STOP_AFTER=seq_model_config — stopping before seq2print_train",
        )
        if printer is not None:
            with step_timer("4.7 printer.close"):
                printer.close()
                time.sleep(1)
        return

    # --- 4.5 + 4.6: training + TFBS (expect GPU; optional utilization enforcement) ---
    util_log = (
        work_dir / "log" / f"gpu_util.{os.environ.get('SLURM_JOB_ID', 'local')}.tsv"
    )
    try:
        interval = float(os.environ.get("SCPRINTER_GPU_SAMPLE_INTERVAL_SEC", "30"))
    except ValueError:
        interval = 30.0
    sampler = _GpuUtilSampler(util_log, interval_sec=interval)
    _torch_cuda_banner("before seq2print_train")
    _msg(f"[GPU] sampling utilization -> {util_log} every {interval:.1f}s")
    sampler.start()
    try:
        if not skip_to_tfbs and not skip_to_tfbs_only:
            with step_timer("4.5 seq2print_train"):
                ensure_seq2print_train_cwd_has_pooch_genome(work_dir)
                train_cmd = [
                    "seq2print_train",
                    "--config",
                    str(config_path),
                    "--temp_dir",
                    str(work_dir / "temp"),
                    "--model_dir",
                    str(work_dir / "model"),
                    "--data_dir",
                    str(work_dir),
                    "--project",
                    project,
                ]
                if use_wandb:
                    train_cmd.append("--enable_wandb")
                run_seq2print_train(train_cmd, work_dir)

        if model_pt is None:
            model_pt = find_newest_model(work_dir / "model", model_prefix)
        _msg("Using trained model:", str(model_pt))

        if not skip_to_tfbs_only:
            with step_timer("4.6 seq_tfbs_seq2print"):
                run_seq_tfbs_seq2print(
                    scp,
                    printer=printer,
                    region_path=str(regions_bed),
                    gpus=gpus,
                    model_path=model_pt,
                    config_path=config_path,
                    group_names=[sample],
                    save_key=save_key,
                    work_dir=work_dir,
                )
    finally:
        wall_sec, max_u = sampler.stop()
    _enforce_gpu_util(wall_sec, max_u, label="seq2print_train+seq_tfbs_seq2print")

    with step_timer("4.7 printer.close"):
        if printer is not None:
            printer.close()
            time.sleep(1)

    # --- Post-hoc manifest (explicitly not tool-native) ---
    with step_timer("4.8 posthoc artifact manifest"):
        write_posthoc_manifest(work_dir, sample)

    _msg("bulk_encode_scprinter.py completed successfully.")


if __name__ == "__main__":
    main()
