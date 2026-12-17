#!/usr/bin/env python3
"""Launch scPrinter ``seq2print_train`` with Slurm/Linux workarounds (see scprinter_cli_wrappers)."""
from __future__ import annotations

from scprinter_cli_wrappers import (
    apply_torch_cudnn_workarounds,
    patch_seq2print_dataloader_num_workers_zero,
    cudnn_disabled,
)


def _patch_seq2print_lora_train_module() -> None:
    import scprinter.seq.scripts.seq2print_lora_train as train_mod

    train_mod.torch.backends.cudnn.benchmark = False
    if cudnn_disabled():
        train_mod.torch.backends.cudnn.enabled = False

    _orig_entry = train_mod.entry

    def entry_with_cudnn_guard(*args, **kwargs):
        import torch

        torch.backends.cudnn.benchmark = False
        if cudnn_disabled():
            torch.backends.cudnn.enabled = False
        return _orig_entry(*args, **kwargs)

    train_mod.entry = entry_with_cudnn_guard


def _patch_genome_fetch_fa_to_plain_fasta() -> None:
    """seq2print_train's dataset does pyfaidx random access per locus. pyfaidx CANNOT seek BGZF:
    it feeds plain .fai byte offsets into Bio.bgzf (which needs virtual offsets) -> either errors
    or decompresses from the file start on every access -> ~32s/locus (caching takes DAYS, GPU idle).
    Point genome.fetch_fa at the staged DECOMPRESSED plain fasta (+ .fai) so pyfaidx reads it
    uncompressed (~ms/locus). Mirrors the precache fix. Patches the class so any hg38 instance is
    covered."""
    import os

    import scprinter as scp

    cache = (os.environ.get("SCPRINTER_DATA") or "").strip()
    if not cache:
        return
    genome_obj = getattr(scp.genome, "hg38", None)
    if genome_obj is None:
        return
    genome_cls = type(genome_obj)
    _orig_fetch_fa = genome_cls.fetch_fa

    def fetch_fa_plain(self):
        for base in ("gencode_v41_GRCh38.fa.gz", "GRCh38.primary_assembly.genome.fa.gz"):
            decomp = os.path.join(cache, base + ".decomp")
            if os.path.exists(decomp) and os.path.exists(decomp + ".fai"):
                print(f"[train-prep] genome.fetch_fa -> decompressed plain fasta {decomp}", flush=True)
                return decomp
        return _orig_fetch_fa(self)

    genome_cls.fetch_fa = fetch_fa_plain


def main() -> None:
    apply_torch_cudnn_workarounds()
    patch_seq2print_dataloader_num_workers_zero()
    _patch_seq2print_lora_train_module()
    _patch_genome_fetch_fa_to_plain_fasta()
    from scprinter.seq.scripts.seq2print_lora_train import main as sc_main

    sc_main()


if __name__ == "__main__":
    main()
