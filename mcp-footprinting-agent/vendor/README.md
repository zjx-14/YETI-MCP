# Vendored trees

Callers, prep, motif, and evaluate run from `drivers/` and the pinned modules in
`drivers/_vendor_pipeline/`. Those are the sources a release carries.

`benchmark_pipeline/` is a local maintainer copy of the upstream benchmark tree.
It is not part of the public release. Create it only in a development checkout
when a check actually needs the upstream files:

```bash
python3 scripts/sync_bundled_pipeline.py --apply
```

That directory stays gitignored. `scripts/sync_clean_release.sh` does not copy it.
`sync_bundled_pipeline()` can stage it onto an execution host only after the
local copy exists. The retired `drivers/access_atac/vendor_overlay/` tree is
also left out of the public release; ACCESS-ATAC uses `drivers/access_atac/vendor`.
