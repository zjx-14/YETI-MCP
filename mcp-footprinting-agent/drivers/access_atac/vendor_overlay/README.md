# Deprecated

ACCESS-ATAC vendor scripts now come from **`benchmark/pipeline`**
`pipelines/access_atac/vendor`, bind-mounted at `/access_atac/vendor` via
`registry/tools.yaml` → `ACCESS-ATAC.container.binds` (same as
`AccessAtacPipeline` on HPC).

The old `vendor_overlay/` copies (`extend(5)`, clip-safe scores) are retired;
sync `paths.pipeline_repo` on the execution host (`sync_bundled_pipeline()`)
instead of patching drivers per machine.
