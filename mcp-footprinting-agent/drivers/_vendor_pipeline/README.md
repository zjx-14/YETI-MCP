# `_vendor_pipeline` — verbatim pipeline modules

Python modules copied **unmodified** from the upstream benchmark prep tree, keeping
their original package paths so imports resolve without edits. Not a user-facing path —
staged prep on the host lives under `{runs_root}/methods/pipeline`.

Drivers that need them put this directory on `PYTHONPATH`:

```bash
export PYTHONPATH="$DRIVERS_DIR/_vendor_pipeline:$PYTHONPATH"
```

Used by:

| Stage | Entry point | Vendored modules it reaches |
|-------|-------------|------------------------------|
| `motif` | `drivers/motif/motif_annotate_cli.py` | `pipelines.footprint_motif.*`, `pipelines.trace.in_container.motif_tf`, `pipelines.trace.tf_list` |
| `evaluate` | `drivers/evaluate/evaluate_cli.py` | `pipelines.benchmark_evaluate.*`, `utils.auprc` |

Runtime requirements: Python 3 + numpy. `sklearn` is optional — `utils/auprc.py`
falls back to a deterministic manual average-precision when it is missing (which is
the case in `biotools`, where both stages run).

## Deliberate omissions

`pipelines/trace/chip_motif_lists.py` is **not** vendored. It is only reached from
`gt_cache.resolve_gt_tf_list()` / `build_benchmark_gt_caches()`, which require the
benchmark's `global_cfg` — the MCP always passes an explicit `--tf-list` instead, so
those functions are unreachable here. Vendoring it would drag in `runners._toml_util`
and `utils.motiffile` for no gain.

## Updating

Two lists in `sync_manifest.txt`:

| Tag | Meaning |
|-----|---------|
| `replace` | Verbatim copy. `scripts/sync_vendor_pipeline.py --apply` overwrites these from `benchmark/pipeline`. |
| `pin` | MCP-owned. The script never writes them. Today: `prep_footprints.py` (`build_footprints_3` + `MAIN_CHR`, still called by `ldsc_cli`) and the two empty `__init__.py` markers that the pipeline tree does not have. |

```bash
python3 scripts/sync_vendor_pipeline.py            # show drift
python3 scripts/sync_vendor_pipeline.py --apply    # replace the replace-set only
```

`--apply` writes `SYNC_STAMP.txt` with the pipeline commit. Do not hand-edit a `replace` file; put MCP-only behavior in `drivers/_lib` or a CLI wrapper and add the path to `pin` if it must stay. The sorted-FIMO-BED shortcut lives in `drivers/_lib/fimo_bed_hits.py` and is installed by `evaluate_cli`, so `evaluate.py` stays on the replace list.

If an import outside this tree appears after a refresh, either add that module to `replace` or confirm the code path is unreachable from the MCP and note it above.

`pipelines/benchmark_step_progress.py` is on the replace list because `run_evaluation` imports `StepProgress` at the start of every evaluate. The commit of the last `--apply` is `SYNC_STAMP.txt`.
