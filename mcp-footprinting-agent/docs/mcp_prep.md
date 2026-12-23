# MCP prep (canonical)

Upstream prep is **defined to match** the shipped reference prep chain in this repo
(same semantics as the benchmark matrix). MCP tools and `drivers/` implement that chain —
see [`prep_parity_contract.md`](prep_parity_contract.md).

## Tools (in order)

| Situation | MCP tools |
|-----------|-----------|
| Catalog ENCODE/GEO fixture | `plan_benchmark_preprocess` → `run_benchmark_preprocess` (one auto step per call) → `preprocess_health` |
| Custom / scATAC / deaminase roadmap | `plan_prep_chain` → `run_prep` / `run_peak_calling` per stage |
| scATAC from **BEDPE** + cell-type table | `run_bedpe_pseudobulk` (registry `bedpe_pseudobulk`); large atlases may use `scripts/*_bedpe_pseudobulk/` Slurm arrays calling the same drivers |
| scATAC from fragments | `run_prep(stage=scatac_pseudobulk)` or `run_scatac_pseudobulk` |
| After prep | `prepare_run` → `submit_job` → `run_downstream` |

Stage tables: [`prep_chain_benchmark_parity.md`](prep_chain_benchmark_parity.md).

## Config

```yaml
paths:
  benchmark_prep_backend: parity   # default — MCP drivers ≡ reference chain
```

Legacy external runner (unusual): [`legacy_prep.md`](legacy_prep.md).

## Normal runs

Use `run_benchmark_preprocess` / `run_prep` / `run_bedpe_pseudobulk` / `run_peak_calling`
per `execution.roadmap`, then `prepare_run` → `submit_job`. No second prep system.

`prepare_run` confirms `pre_shifted`. A fragments input writes `pre_shifted.path` as `4/-5`. Every caller receives that value and does not shift an already corrected BAM again. If neither the argument nor `pre_shifted.path` is set on a Tn5 assay, the caller stops and asks. An omitted assay is not treated as ATAC-seq. An omitted genome is not treated as hg38.
