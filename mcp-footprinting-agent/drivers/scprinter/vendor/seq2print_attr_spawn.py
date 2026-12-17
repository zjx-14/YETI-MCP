#!/usr/bin/env python3
"""Launch scPrinter ``seq2print_attr`` (``evaluation_model.entrance``) with cuDNN disabled by default.

``seq_tfbs_seq2print`` shells out to ``seq2print_attr``; without this wrapper the attr subprocess
still hits ``CUDNN_STATUS_NOT_INITIALIZED`` on Linux + pip cu124 wheels.

Opt out: ``SCPRINTER_SEQ2PRINT_USE_NATIVE_ENTRY=1``.
"""
from __future__ import annotations

import os

from scprinter_cli_wrappers import (
    apply_torch_cudnn_workarounds,
    patch_seq2print_dataloader_num_workers_zero,
)


def _force_cpu_if_requested() -> None:
    """When SCPRINTER_ATTR_CPU=1, force evaluation_model onto CPU so 4.6 attribution can run on a
    GPU-less node (hygon). evaluation_model hardcodes CUDA (.cuda(), torch.cuda.set_device,
    device="cuda"); redirect all of that to CPU. Lets us free the GPU after 4.5 training."""
    if os.environ.get("SCPRINTER_ATTR_CPU") != "1":
        return
    import torch

    torch.cuda.set_device = lambda *a, **k: None
    torch.cuda.empty_cache = lambda *a, **k: None
    torch.cuda.synchronize = lambda *a, **k: None
    torch.Tensor.cuda = lambda self, *a, **k: self
    torch.nn.Module.cuda = lambda self, *a, **k: self

    def _redir(x):
        return "cpu" if isinstance(x, str) and "cuda" in x else x

    for cls in (torch.Tensor, torch.nn.Module):
        _orig_to = cls.to

        def _to(self, *a, _orig_to=_orig_to, **k):
            a = tuple(_redir(x) for x in a)
            if "device" in k:
                k["device"] = _redir(k["device"])
            return _orig_to(self, *a, **k)

        cls.to = _to

    _orig_device = torch.device

    def _device(*a, **k):
        if a and isinstance(a[0], str) and "cuda" in a[0]:
            return _orig_device("cpu")
        return _orig_device(*a, **k)

    torch.device = _device
    print("[seq2print_attr_spawn] SCPRINTER_ATTR_CPU=1 -> forcing CPU (cuda->cpu)", flush=True)


def _patch_genome_fetch_fa_to_plain_fasta() -> None:
    """Use the indexed plain FASTA staged for pyfaidx random access in attribution."""
    import scprinter as scp

    cache = (os.environ.get("SCPRINTER_DATA") or "").strip()
    if not cache:
        return
    genome_obj = getattr(scp.genome, "hg38", None)
    if genome_obj is None:
        return
    genome_cls = type(genome_obj)
    original_fetch_fa = genome_cls.fetch_fa

    def fetch_fa_plain(self):
        for base in ("gencode_v41_GRCh38.fa.gz", "GRCh38.primary_assembly.genome.fa.gz"):
            decomp = os.path.join(cache, base + ".decomp")
            if os.path.exists(decomp) and os.path.exists(decomp + ".fai"):
                print(
                    f"[attr-prep] genome.fetch_fa -> indexed plain fasta {decomp}",
                    flush=True,
                )
                return decomp
        return original_fetch_fa(self)

    genome_cls.fetch_fa = fetch_fa_plain


def main() -> None:
    apply_torch_cudnn_workarounds()
    patch_seq2print_dataloader_num_workers_zero()
    _force_cpu_if_requested()
    _patch_genome_fetch_fa_to_plain_fasta()
    from scprinter.seq.scripts.evaluation_model import entrance

    print(
        "[seq2print_attr_spawn] cuDNN disabled="
        f"{__import__('torch').backends.cudnn.enabled is False}",
        flush=True,
    )
    entrance()


if __name__ == "__main__":
    main()
