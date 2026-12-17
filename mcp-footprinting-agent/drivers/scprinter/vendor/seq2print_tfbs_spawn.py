#!/usr/bin/env python3
"""Launch scPrinter ``seq2print_tfbs`` (``generate_TFBS_bigwig.main``) with cuDNN disabled by default.

``seq_tfbs_seq2print`` shells out to ``seq2print_tfbs`` after attribution; without this wrapper the
TFBS subprocess still hits ``CUDNN_STATUS_NOT_INITIALIZED`` on Linux + pip cu124 wheels.

Opt out: ``SCPRINTER_SEQ2PRINT_USE_NATIVE_ENTRY=1``.
"""
from __future__ import annotations

from scprinter_cli_wrappers import apply_torch_cudnn_workarounds


def main() -> None:
    apply_torch_cudnn_workarounds()
    from scprinter.seq.scripts.generate_TFBS_bigwig import main as tfbs_main

    import torch

    print(
        "[seq2print_tfbs_spawn] cuDNN disabled="
        f"{torch.backends.cudnn.enabled is False}",
        flush=True,
    )
    tfbs_main()


if __name__ == "__main__":
    main()
