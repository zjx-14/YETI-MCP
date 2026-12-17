# Vendored scPrinter pipeline modules

Copied VERBATIM from the validated HPC pipeline at
`paths.pipeline_repo/pipelines/scprinter/` on the execution host.
Do not edit — re-copy from the source if it changes upstream.

- `bulk_encode_scprinter.py`  steps 4.1-4.7 of the bulk BAM+peaks flow.
- `scprinter_cli_wrappers.py` and `seq2print_{train,attr,tfbs}_spawn.py` are its
  upstream CUDA/cuDNN-safe subprocess wrappers.
- `print_multiscale.py`       PRINT multiscale footprints via `tl.get_footprint_score`,
  written to `print_footprints/<sample>_PRINT.bed` (BED5).
- `print_footprint.py`        from `scprinter_benchmark/in_container/`. The CPU-only
  PRINT caller: loads the printer built by steps 4.1-4.4 and thresholds
  `get_footprint_score` straight into a scored BED. Deliberately avoids
  `seq2PRINTDataset.cache()`, which never completes on bulk data (upstream
  scPrinter issue #112) — this is why PRINT mode needs no GPU and no training.
- `run_scprinter_step48.py`  upstream attribution, TF-MoDISco and FiNeMo driver.

NOT vendored, and why:
- `encode_driver.py`   host-side orchestration (apptainer argv assembly, offline pooch
  cache staging, torch cu124 wheel sync). The MCP owns container invocation, so its
  steps 3 and 4 are re-expressed in `run_scprinter_prep.sh` instead.
- `single_cell_encode_scprinter.py`  the fragments-in workflow; this port covers the
  bulk BAM+peaks path that the registry's `inputs` describe.
- `scprinter_bed.py`   host-side; its bigwig->BED5 core is ported into
  `../scprinter_to_bed.py`.
