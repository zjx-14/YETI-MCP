"""Shared Slurm/Linux workarounds for scPrinter seq2print_train / attr / tfbs CLIs."""
from __future__ import annotations

import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parent
TRAIN_SPAWN = _ROOT / "seq2print_train_spawn.py"
ATTR_SPAWN = _ROOT / "seq2print_attr_spawn.py"
TFBS_SPAWN = _ROOT / "seq2print_tfbs_spawn.py"


def cudnn_disabled() -> bool:
    raw = (os.environ.get("SCPRINTER_DISABLE_CUDNN") or "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def use_native_entry() -> bool:
    raw = (os.environ.get("SCPRINTER_SEQ2PRINT_USE_NATIVE_ENTRY") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def apply_torch_cudnn_workarounds() -> None:
    import torch

    torch.backends.cudnn.benchmark = False
    if cudnn_disabled():
        torch.backends.cudnn.enabled = False
    raw_v8 = (os.environ.get("SCPRINTER_TORCH_CUDNN_V8_API_DISABLED") or "").strip().lower()
    if raw_v8 in ("1", "true", "yes", "on"):
        os.environ["TORCH_CUDNN_V8_API_DISABLED"] = "1"


def patch_seq2print_dataloader_num_workers_zero() -> None:
    import scprinter.seq.dataloader as dataloader_mod

    _orig = dataloader_mod.seq2PRINTDataLoader

    def seq2PRINTDataLoader_main_process(*args, **kwargs):
        kw = dict(kwargs)
        kw["num_workers"] = 0
        kw["persistent_workers"] = False
        return _orig(*args, **kw)

    dataloader_mod.seq2PRINTDataLoader = seq2PRINTDataLoader_main_process


def _apply_attr_test_caps(args: list[str]) -> list[str]:
    """Fast-test caps for the seq2print_attr CLI subprocess: override --end (#peaks attributed)
    and/or --sample via env (SCPRINTER_ATTR_END / SCPRINTER_ATTR_SAMPLE). Unset in production."""
    def _set_opt(a: list[str], opt: str, val: str, add_if_missing: bool = True) -> list[str]:
        if opt in a:
            i = a.index(opt)
            if i + 1 < len(a):
                a[i + 1] = str(val)
        elif add_if_missing:
            a += [opt, str(val)]
        return a

    end_ovr = os.environ.get("SCPRINTER_ATTR_END")
    if end_ovr not in (None, ""):
        args = _set_opt(args, "--end", end_ovr, add_if_missing=True)
    samp_ovr = os.environ.get("SCPRINTER_ATTR_SAMPLE")
    if samp_ovr not in (None, ""):
        args = _set_opt(args, "--sample", samp_ovr, add_if_missing=False)
    return args


def _rewrite_cli_argv(argv: list[str]) -> list[str]:
    if use_native() or len(argv) < 1:
        return argv
    exe = Path(str(argv[0])).name
    if exe == "seq2print_train" and TRAIN_SPAWN.is_file():
        return [sys.executable, str(TRAIN_SPAWN), *argv[1:]]
    if exe == "seq2print_attr" and ATTR_SPAWN.is_file():
        return [sys.executable, str(ATTR_SPAWN), *_apply_attr_test_caps(list(argv[1:]))]
    if exe == "seq2print_tfbs" and TFBS_SPAWN.is_file():
        return [sys.executable, str(TFBS_SPAWN), *argv[1:]]
    return argv


def use_native() -> bool:
    return use_native_entry()


def _evaluation_model_kwargs_to_argv(**kw: Any) -> list[str]:
    """Build ``seq2print_attr`` CLI argv from ``evaluation_model.main`` keyword args."""
    # Optional fast end-to-end test overrides (unset in production): cap the number of peaks
    # attributed (--end) and/or the background sample, so the whole attr->tfbs->bigwig chain can
    # be validated in minutes instead of ~8h over all ~50k peaks.
    _end_ovr = os.environ.get("SCPRINTER_ATTR_END")
    if _end_ovr not in (None, ""):
        kw["end"] = int(_end_ovr)
    _samp_ovr = os.environ.get("SCPRINTER_ATTR_SAMPLE")
    if _samp_ovr not in (None, "") and kw.get("sample") is not None:
        kw["sample"] = int(_samp_ovr)
    argv: list[str] = [
        "--pt",
        str(kw["pt"]),
        "--genome",
        str(kw["genome"]),
        "--peaks",
        str(kw["peaks"]),
        "--start",
        str(kw.get("start", 0)),
        "--end",
        str(kw.get("end", -1)),
    ]
    models = kw.get("models")
    if models is not None:
        argv.extend(["--models", str(models)])
    if kw.get("method") is not None:
        argv.extend(["--method", str(kw["method"])])
    if kw.get("wrapper") is not None:
        argv.extend(["--wrapper", str(kw["wrapper"])])
    if kw.get("nth_output") is not None:
        argv.extend(["--nth_output", str(kw["nth_output"])])
    if kw.get("write_numpy"):
        argv.append("--write_numpy")
    gpus = kw.get("gpus")
    if gpus is not None:
        argv.append("--gpus")
        if isinstance(gpus, (list, tuple)):
            argv.extend(str(g) for g in gpus)
        else:
            argv.append(str(gpus))
    if kw.get("overwrite"):
        argv.append("--overwrite")
    if kw.get("decay") is not None:
        argv.extend(["--decay", str(kw["decay"])])
    extra = kw.get("extra")
    if extra:
        argv.extend(["--extra", str(extra)])
    if kw.get("model_norm") is not None:
        argv.extend(["--model_norm", str(kw["model_norm"])])
    if kw.get("sample") is not None:
        argv.extend(["--sample", str(kw["sample"])])
    if kw.get("silent"):
        argv.append("--silent")
    if kw.get("save_norm"):
        argv.append("--save_norm")
    if kw.get("save_key") is not None:
        argv.extend(["--save_key", str(kw["save_key"])])
    save_names = kw.get("save_names")
    if save_names is not None:
        argv.extend(["--save_names", str(save_names)])
    return argv


def _spawn_subprocess_env(base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base if base is not None else os.environ)
    if cudnn_disabled():
        env.setdefault("SCPRINTER_DISABLE_CUDNN", "1")
    raw_v8 = (os.environ.get("SCPRINTER_TORCH_CUDNN_V8_API_DISABLED") or "").strip().lower()
    if raw_v8 in ("1", "true", "yes", "on"):
        env["TORCH_CUDNN_V8_API_DISABLED"] = "1"
    return env


def _merge_spawn_env(kwargs: dict[str, Any]) -> dict[str, Any]:
    kw = dict(kwargs)
    kw["env"] = _spawn_subprocess_env(kw.get("env"))
    return kw


@contextmanager
def patch_evaluation_model_main_subprocess():
    """When ``seq_tfbs_seq2print`` has one GPU it calls ``evaluation_model.main`` in-process.

    Route that call through ``seq2print_attr_spawn.py`` so cuDNN stays disabled in a clean process.
    """
    if use_native():
        yield
        return
    try:
        from scprinter.seq.scripts import evaluation_model as ev_mod
    except ImportError:
        yield
        return

    _orig_main = ev_mod.main

    def _main_via_attr_spawn(*args: Any, **kwargs: Any) -> None:
        if args:
            raise TypeError("evaluation_model.main positional args not supported by attr spawn")
        argv = _evaluation_model_kwargs_to_argv(**kwargs)
        cmd = [sys.executable, str(ATTR_SPAWN), *argv]
        subprocess.run(cmd, check=True, env=_spawn_subprocess_env())

    ev_mod.main = _main_via_attr_spawn  # type: ignore[method-assign]
    try:
        yield
    finally:
        ev_mod.main = _orig_main  # type: ignore[method-assign]


@contextmanager
def patch_subprocess_seq2print_clis():
    """Rewrite seq2print_train / seq2print_attr / seq2print_tfbs subprocess argv to wrapper scripts."""
    if use_native():
        yield
        return

    _orig_run = subprocess.run
    _orig_popen = subprocess.Popen
    _orig_check_call = subprocess.check_call
    _orig_call = subprocess.call

    def _as_list(args: Any) -> list[str]:
        if isinstance(args, str):
            return _rewrite_cli_argv(args.split())
        return _rewrite_cli_argv(list(args))

    def _maybe_spawn_env(args: Any, kw: dict[str, Any]) -> dict[str, Any]:
        argv = _as_list(args)
        if argv != list(args if not isinstance(args, str) else args.split()):
            return _merge_spawn_env(kw)
        exe = Path(str(argv[0])).name if argv else ""
        if exe.endswith("_spawn.py"):
            return _merge_spawn_env(kw)
        return kw

    def patched_run(args, *a, **kw):
        new_kw = _maybe_spawn_env(args, kw)
        return _orig_run(_as_list(args), *a, **new_kw)

    def patched_popen(args, *a, **kw):
        new_kw = _maybe_spawn_env(args, kw)
        return _orig_popen(_as_list(args), *a, **new_kw)

    def patched_check_call(args, *a, **kw):
        new_kw = _maybe_spawn_env(args, kw)
        return _orig_check_call(_as_list(args), *a, **new_kw)

    def patched_call(args, *a, **kw):
        new_kw = _maybe_spawn_env(args, kw)
        return _orig_call(_as_list(args), *a, **new_kw)

    subprocess.run = patched_run  # type: ignore[method-assign]
    subprocess.Popen = patched_popen  # type: ignore[method-assign]
    subprocess.check_call = patched_check_call  # type: ignore[method-assign]
    subprocess.call = patched_call  # type: ignore[method-assign]
    try:
        yield
    finally:
        subprocess.run = _orig_run  # type: ignore[method-assign]
        subprocess.Popen = _orig_popen  # type: ignore[method-assign]
        subprocess.check_call = _orig_check_call  # type: ignore[method-assign]
        subprocess.call = _orig_call  # type: ignore[method-assign]
