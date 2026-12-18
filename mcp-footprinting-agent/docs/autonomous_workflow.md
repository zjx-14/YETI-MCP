# Unattended workflow (autopilot)

MCP can run through **setup → prep → caller → downstream** (or catalog benchmark) without further Cursor turns after the user confirms `plan_request`.

There is no server-side Q-table draft store. Do not create one, and do not read one back into a new session. User paths live on the confirmed plan as `user_inputs`.

## Confirm everything before unattended run

Unattended mode **does not** fill in defaults for the user inside Autopilot. Every run parameter must be confirmed with the user in the steps below and written into `user_inputs`.

1. **User input** — `plan_request` with `confirm` omitted or false, passing the user's `bam` / `peaks` / `fragments` / `sumstats` / `phenotype_table` and the chosen caller. Show What this run is (`what_this_run_is.markdown_table`) every time, demo or not, then `downloads_and_prep.markdown_table`, that plan, and the time reference. Environment setup and preprocessing are two different major steps. List only steps that will run. A finished or skipped step is not listed. In that same turn, demo or not, include the Q question table (Table A, every parameter row) and the E question table (Table B, every E row or an empty table). Then stop so the user can confirm execution or request a change. Pass `confirm=True` only after the user confirms that complete plan. The genome must be confirmed by the user.
2. **Do not fill gaps from a template** — without BAM, peaks, or fragments, do not switch to `benchmark_template`, and do not replace the user's experiment with a site HPC config.
3. **Where paths are checked** — SSH checks files only on the SSH host, local mode checks them only locally, and Apptainer checks both the host bind and visibility inside the container.
4. **Workdir** — `plan_workdir(confirm_workdir=True)` → record `workdir_confirmed=True` on the plan
5. **Config audit** — `plan_autonomous_workflow()` → show the user **`config_audit`** (`missing` must be empty)
6. **Lock the config** — `plan_autonomous_workflow(confirm_autonomous_config=True)` (the user agrees in this conversation)
7. **Start** — `run_autonomous_workflow(confirm_autopilot=True)`

`frozen_config` and `tool_confirms` in the manifest record only the items confirmed above. Autopilot does not set `confirm_*=True` on its own.

**Probe remediation (optional):** the manifest field `auto_remediate_probe` is true when the user waives `auto_remediate`
or sets `user_inputs.auto_remediate_probe=True`. If a phase fails, Autopilot calls the same probe step as `plan_remediation`
(for example `check_run_readiness`) **at most once**, then **retries that phase once**.
Audit: `{session_dir}/remediation_audit.jsonl`. It does not pull, ensure, or prepare on its own (those stay `manual_steps`).

## Phase routing (automatic)

| Profile | Phases |
|---------|--------|
| `benchmark_template` + `dataset` | `setup` → `preprocess` → `benchmark` |
| `user_paths` + `call_with_registry` | `setup` → `prep_chain` (if needed) → `caller` → `downstream` |
| `evaluate_external_only` | `setup` → `external_evaluate` |

Override with `plan_autonomous_workflow(phases=[...])` only when you know the roadmap.

## User `paths` keys (`user_inputs`)

| Key | Use |
|-----|-----|
| `bam` | Bulk / post-prep aligned BAM |
| `peaks` | Peaks BED (skip MACS2 when set) |
| `fragments` | scATAC fragments.tsv.gz |
| `fastq_r1` / `fastq_r2` | Deaminase prep chain |
| `bedpe` | scATAC BEDPE pseudobulk |
| `barcodes` / `barcode_map` | scATAC aggregation |
| `chip_bed` | Evaluate / motif |
| `footprint_bed` | External evaluate only |
| `calling_track` | MPBS / external track |
| `sumstats` | GWAS single-trait (`run_gwas` composite) |

**GWAS phenotype table (Q21):** for `gwas_ldsc`, `gwas_gchromvar`, and `gwas_full`, `plan_phenotype_table(phenotype_table=…)` shows the user's phenotype table and each phenotype's data path. After they agree, `confirm_phenotype_table=True`. GWAS goals stay blocked until that confirmation. `plan_gwas_trait_scope` remains the Vuckovic catalog shortcut and does not replace Q21.

**GWAS trait scope (multi-trait enrichment):** `plan_gwas_trait_scope(preset='quick4'|trait_ids=[...])` → user confirms → `confirm_trait_scope=True` writes `gwas_trait_ids`, `gwas_validation_root`, `gwas_trait_scope_confirmed` into `user_inputs`. Autopilot downstream runs one `run_gwas` per trait. Presets: `all20`, `pipeline_pilot`, `quick4`. Batch without autopilot: `run_gwas_trait_scope(...)`.

`user_inputs` fields used by autopilot: `scatac_mode`, `downsample_pct`, `scope_mode`, `cell_line`, `genome_mode`, `chroms`, `pre_shifted`, `metrics_axis`, `gwas_n`, `trait_id`, `gwas_trait_ids`, etc. (frozen in manifest at start).

## Tools

| Tool | Role |
|------|------|
| `plan_gwas_trait_scope(...)` | Pick Vuckovic blood traits + sumstats paths for LDSC/gchromVAR |
| `run_gwas_trait_scope(...)` | Submit `run_gwas` per trait in scope |
| `plan_autonomous_workflow(...)` | Preview manifest + phases |
| `run_autonomous_workflow(confirm_autopilot=True)` | On Slurm, submit one progress job for the whole plan and return its id. Otherwise run the phase loop in this process |

Remote scientific jobs are submitted through the selected executor. The remote host does not run `mcp_footprint`.

On Slurm, `run_setup_environment` and `run_autonomous_workflow` submit one progress job (`yeti-progress`). That job runs the whole confirmed plan: setup, then each later phase, waiting until the phase job finishes before the next one. `workflow_health` and `setup_health` read `{runs_root}/_setup/progress_driver.json` and the current child job. The MCP process does not have to stay connected.

## Progress

`{runs_root}/_autopilot/<session>/`:

- `manifest.json` — plan + `user_inputs` snapshot + `auto_confirm`
- `autopilot_state.json` — per-phase results
- `autopilot.log` — timeline

## Parameters

- `poll_interval_sec` (default 120)
- `max_wait_hours` (default 168) — per remote job wait budget inside the local loop
- `skip_setup=True` — skip environment setup replay
- `run_inline` — accepted; orchestration stays in this process either way

## Limits

- Prep chain supports wired stages: scATAC pseudobulk/BEDPE, deaminase prep, pseudocutsite, downsample, peak calling. Unmapped `plan_prep_chain` steps fail with an explicit error.
- scATAC requires `scatac_mode` in `user_inputs` (e.g. `library`) before autopilot.
- External evaluate runs `assess_external_footprint` inside `plan_external_evaluate_workflow`; ambiguous motif stage must be resolved in the Q table (`motif_stage`) before start.
- Setup steps that spawn **nested** long jobs (scPrinter cold start) may still need manual `check_run_readiness` first.

## Agent note

After `run_autonomous_workflow`, do not poll every turn unless asked. On Slurm, `workflow_health` reads the progress job. Otherwise point users at `autopilot_state.json`.
