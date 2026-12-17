# Prep parity contract (MCP ≡ reference matrix)

**Rule:** Upstream prep in `mcp-footprinting-agent` is **not** an alternate design. Stage
order, assay routing, and downsample units are defined to match the **shipped reference**
prep chain in this repository (vendor snapshot of the benchmark matrix code).

MCP tools:

- `plan_prep_chain` — same ordering as the reference `prep_steps` + downsample rules
- `plan_benchmark_preprocess` / `run_benchmark_preprocess` — catalog fetch + those stages
- `run_prep` / `run_bedpe_pseudobulk` / `run_peak_calling` — execute `drivers/` ports

There is **no** workflow of “run MCP prep → discover a gap → switch to an external checkout”.
If behavior diverges, fix the **driver or plan** and refresh vendored modules via
`scripts/sync_vendor_pipeline.py` — do not delegate prep to a second system.

## Stage map (MCP → reference)

| MCP `mcp_stage` / registry | Reference step |
|----------------------------|----------------|
| `deaminase_prep` | `deaminase_prep` |
| `pseudocutsite` | `deaminase_pseudocutsite` |
| `scatac_pseudobulk` | `scatac_pseudobulk` |
| `bedpe_pseudobulk` | `bedpe_pseudobulk` |
| `downsample` | `downsampling` (`read` / `cell` / `site` per assay) |
| `peaks` / `run_peak_calling` | peaks + `prepare_peaks_for_rgt` |
| `liftover_fragments` | SHARE-seq liftover to hg38 fragments |
| Catalog handoff | `prep/input.json` fields → `prepare_run(bam=, peaks=)` |

Detailed per-assay tables: [`prep_chain_benchmark_parity.md`](prep_chain_benchmark_parity.md).

## Custom data (e.g. BEDPE atlases)

Large scATAC BEDPE runs use the same driver entry points as the reference
(`run_bedpe_pseudobulk` / `build_bedpe_pseudobulk.sh`). Slurm array wrappers under
`scripts/*_bedpe_pseudobulk/` are optional scale-out; semantics stay on those drivers.

## Maintainer

- Reference paths: `mcp_footprint/prep_parity.py` → `REFERENCE_*` constants
- Contract test: `tests/test_prep_parity_contract.py`
- Operator summary: [`mcp_prep.md`](mcp_prep.md)
