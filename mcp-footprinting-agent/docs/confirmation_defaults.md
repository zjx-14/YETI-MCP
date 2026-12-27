# MCP confirmation defaults (catalog-aligned)

The server-side Q-table draft store is retired. These defaults are catalog values a tool may
propose. They are not a second session state, and they are not a substitute
for a value the user has not given. Genome still requires a Q-table confirmation.

Defaults live in MCP (`method_config`, `genome_scope`, bundled TF/motif lists). Gates propose these values; do not invent other chrom lists.

## Question ledger

Question **numbers** used throughout this file (`Q2`, `Q5b`, `Q9b`, `Q10b`, `Q13`–`Q21`, …)
are **stable slots** and must not be renumbered; new
questions are **appended**. The full option tables and the canonical slot list are defined
**once**, in [`questionnaire.md`](questionnaire.md). How those questions are
reported is defined **once**, in
[`../AGENTS.md`](../AGENTS.md) → "Question ledger" (canonical slots plus per-session
extras, shown during questionnaire and again at confirm time). Do not restate either format or the
option tables here — this file documents per-stage defaults, not the slot list.

## Upstream prep (scATAC / deaminase)

MCP **`prepare_run`** only renders the caller. Prep is always MCP drivers first — see [`mcp_prep.md`](mcp_prep.md). Use **`plan_prep_chain`** → **`run_prep`** / **`run_peak_calling`** / **`run_bedpe_pseudobulk`** before **`prepare_run`**. Stage order: [`prep_chain_benchmark_parity.md`](prep_chain_benchmark_parity.md).

| Assay | Typical MCP order |
|-------|----------------------------------------|
| **scATAC** | `scatac_pseudobulk` → (`downsample` if pct&lt;100) → peaks → `prepare_run` → caller → motif → evaluate |
| **deaminase** (every caller except ACCESS-ATAC, including scPrinter) | deaminased BAM → `pseudocutsite` → (`downsample`) → peaks → `prepare_run` → … . A FASTQ pair runs `deaminase_prep` first |
| **ACCESS-ATAC** | deaminased BAM → **no** pseudocutsite → **`plan_peaks_source`** (user peaks first; else `peaks_source=internal`) → **`plan_access_bias`** (skip unless naked BAM) → `prepare_run(ACCESS-ATAC)` → … . A FASTQ pair runs `deaminase_prep` first |

A deaminase time estimate uses the library read count (K562 105000000, GM12878 250000000). It does not wait for `pseudocutsite`. The caller job for every method except ACCESS-ATAC still waits for that BAM.

`prepare_run` responses include **`prep_chain_plan`** for the declared assay/caller.

`confirm_auto_remediate` is the opt-in for `run_remediation` probe steps. It is off until this turn passes `confirm_auto_remediate=True` or the user waives `auto_remediate`.

## Q table and request plan before configure or run

There is **no** server-side ledger tool. The agent shows the canonical **Q table** (`Q1`–`Q21` plus session extras) in the
chat ([`AGENTS.md`](../AGENTS.md) → Question ledger).

| Step | Agent action |
|------|----------------|
| Collect answers | Ask missing slots; record values on the Q table / `plan_request` fields |
| Show full Q table | Every canonical row, including `not asked` / `n/a` where applicable |
| User OK | User agrees in **this turn** (no server ledger write) |
| Show path | `plan_request(...)` — `setup_steps`; do not download yet |
| User OK path | `plan_request(..., confirm=True)` |
| Before run files / submit | Show the Q table again; pass required `confirm_*` on `prepare_run` / `submit_job` |

`ensure_*`, `fetch_benchmark_data`, `stage_benchmark_*`, and `pull_container_images` refuse until
`plan_request` is confirmed.

## Request plan before environment setup

| Step | Agent action |
|------|----------------|
| Ask | `prompt_input_mode`, `prompt_data_provenance`, `prompt_assay`, `prompt_analysis_goal`, `prompt_recommendation_preference` (and `prompt_fixed_choice` for the other fixed slots). Show each option's explanation and judgment. Then genome and caller when calling from raw data |
| Show the path | `plan_request(...)` — show `table_a`, `setup_steps`; do not download yet |
| User OK | `plan_request(..., confirm=True)` |
| Then | workdir, then only the tools in `setup_steps` |

`ensure_*`, `fetch_benchmark_data`, `stage_benchmark_*`, and `pull_container_images` refuse until the plan is confirmed, and refuse a tool the plan does not list.

## Execution workdir (`plan_workdir` / all writes)

| Step | Agent action |
|------|----------------|
| Before any run | `plan_workdir()` → show paths under `paths.runs_root` and `workspace.*` (no mkdir) |
| User OK paths | `confirm_workdir=True` (records approval; still no mkdir) |
| User OK create dirs | `confirm_create_dirs=True` on `plan_workdir`, `prepare_run`, `pull_container_images`, `fetch_benchmark_data`, or `run_setup_environment` |
| Override at deploy | `FOOTPRINT_MCP_RUNS_ROOT` (re-read on MCP server restart; user must re-confirm) |

Derived paths (from config templates): `{runs_root}/_references`, `{runs_root}/benchmark_data`, staged `drivers_dir`.

## Docker images (`container_runtime: docker`)

| Step | Agent action |
|------|----------------|
| Config | `FOOTPRINT_MCP_CONTAINER_RUNTIME=docker` or `config/site/docker.example.yaml` fragment |
| Plan | `plan_docker_environment(probe=True)` |
| User OK pull | `pull_container_images(confirm_workdir=True, confirm_pull=True)` |
| Runs | `submit_job(ensure_image=True)` → `docker pull` if missing |

User-built local tags: set `execution.docker_aliases` to map registry refs → local image names.

## Apptainer binary (`container_runtime: apptainer`)

Default HPC runtime. Skip this block when `container_runtime: docker`.

| Step | Agent action |
|------|----------------|
| Probe | `plan_apptainer_environment(probe=True)` after `plan_request(..., confirm=True)` |
| Missing binary | `install_remote_apptainer(version="1.4.5")` — unprivileged `~/.local/apptainer/1.4.5`, link `~/.local/bin/apptainer` |
| Already on PATH | Do not reinstall. Continue to workdir and `check_images` |
| Off PATH only | Add `$HOME/.local/bin` to the login PATH and probe again |

`.sif` files under `containers_dir` are checked later by `check_images`. Installing Apptainer does not pull images.

## Image download time and the full pull

The note for this step is [`image_pull_timing.md`](image_pull_timing.md), served as `footprint://guide/image-pull-timing`. A session loads that guide when the user message matches the `image-pull-timing` index route. The same caveats are on `plan_request`, `pull_container_images`, and `run_setup_environment`, which are the texts read when those calls run.

## Cell-line TF panel + MA allowlist (K562 / GM12878)

| Item | MCP |
|------|-----|
| TF names | `references.tf_list_by_cell_line` → bundled `data/tf_lists/` (maintainer refresh via scripts under `scripts/`, see script header) |
| JASPAR MA filter | `references.motif_accessions_by_cell_line` — bundled `data/motif_lists/` |
| Scope gate | `plan_tf_scope` / `prepare_run` sets `motif_accessions_path` → `extra.motif_accessions` for **motif**, evaluate, and **mpbs_peak** (MA-filtered FIMO subdirs) |
| RGT-HINT MPBS track | Caller writes `{prefix}_calling_signal.wig` for peak MPBS / `RGT-HINT-MPBS-TC` |

Do not use TRACE `tf_list.txt` for benchmark evaluate.

## Evaluate ground truth / Reference Set (Zenodo 23171650)

| Step | Agent action |
|------|----------------|
| Before evaluate | `plan_evaluate_ground_truth()` — user paths skip download; else show `missing_archives` |
| User OK workdir | `plan_workdir(confirm_workdir=True)` |
| User OK download | `stage_benchmark_reference_set(confirm_workdir=True, confirm_download=True, archives=[...])` |
| Link bound cache | `import_evaluate_reference_set_cache(..., confirm_import=True)` |
| User OK use staged GT | `confirm_evaluate_gt_staging()` |
| Evaluate | `run_downstream(stage=evaluate)` uses `cache_root` only if confirmed + imported — **no Zenodo fetch at evaluate** |

User-supplied `cache_root` / `chip_bed` / `tf_list` in planning: do not call `stage_benchmark_reference_set`.

## ChIP union BEDs (Zenodo 23060054)

| Step | Agent action |
|------|----------------|
| Plan | `plan_chip_union_staging()` or `plan_evaluate_ground_truth()` → `chip_union_plan` / `missing_chip_archives` |
| User OK download | `stage_benchmark_chip_unions(confirm_workdir=True, confirm_download=True)` |
| Install BED paths | `import_chip_union_beds(confirm_workdir=True, confirm_import=True)` |
| Token on host | `FOOTPRINT_ZENODO_TOKEN_23060054` (or `FOOTPRINT_ZENODO_ACCESS_TOKEN`) |

User-provided `chip_bed=` skips Zenodo chip staging.

## FIMO sorted BED6 cache (Zenodo 23171620)

| Step | Agent action |
|------|----------------|
| Plan | `plan_fimo_cache_staging()` or `plan_evaluate_ground_truth()` → `fimo_plan` |
| User OK download (~7.5 GiB) | `stage_benchmark_fimo_cache(confirm_workdir=True, confirm_download=True)` |
| User OK recompute | `ensure_fimo(fimo_root=<benchmark_fimo_cache.default_root>, submit=True)` (Slurm) |
| Token | `FOOTPRINT_ZENODO_TOKEN_23171620` |

User `fimo_root=` skips Zenodo. Reference Set can be rebuilt at evaluate without pre-import (`recompute_options` in plan).

## Genomic range (`plan_genome_scope` / `prepare_run`)

| Choice | Default | Source |
|--------|---------|--------|
| Full vs partial genome | Ask user; partial via `chroms=` | Shared prep `--chroms` |
| Smoke chroms (non-split callers) | `chr20` | MCP peak/scPrinter smoke docs |
| BinDNase `train_chroms` | chr1–16 | `[tools.bindnase].train_chroms` |
| BinDNase `test_chroms` (validation) | chr17–22, chrX | `[tools.bindnase].test_chroms` |
| BinDNase `chrom_mode` | `holdout` | `[tools.bindnase].chrom_mode`. Optional `cross_cell` is not the default: `train_cell='K562'` or `'GM12878'` uses that line's provided ChIP-seq, and both training and prediction use chr1–22,X. |
| MILLIPEDE `mode` | **`unsupervised`** | `[tools.millipede].mode` |
| MILLIPEDE train/test ask? | **No** unless `mode=supervised` | Same + driver `run_millipede_prep.sh` |
| MILLIPEDE train/test (if supervised) | same chr1–16 / chr17–22,X | `[tools.millipede].train_chroms/test_chroms` |
| MILLIPEDE `bin_type` | `M2` | `[tools.millipede].bin_type` |

Smoke supervised (BinDNase only): `train=chr1,chr2` / `test=chr22` (MCP convenience; not a TOML field).

## Cut-site shift (`plan_cut_shift`)

| Assay | Proposed `pre_shifted` |
|-------|------------------------|
| DNase, or a pseudocutsite-adapted BAM | no gate (`0`) |
| ATAC / deaminase | `0` (raw → drivers apply +4/−5) |
| scATAC | `4/-5` (CellRanger fragments convention) |

Matches MCP `shift_plan.py` / published ATAC shift conventions.

Every caller uses that same record on `--pre-shifted` and on `pre_shifted.path`. On Tn5, a raw record (`0`) applies +4/−5 once, `4/-5` applies no further shift, and `4/-4` walks the minus strand back to +4/−5. DNase and pseudo-cutsite apply no Tn5 shift. An empty Tn5 record stops and asks. The BAM filename is not the record. An omitted demo assay is not ATAC-seq, and an omitted track genome is not hg38.

## Motif / TF scope (`plan_tf_scope`)

| Preference | Default |
|------------|---------|
| Motif-informed callers | Propose `cell_chip` + cell line list when K562/GM12878 |
| Smoke | `max_motifs=N` |
| Full library | requires explicit `confirm_tf_scope=True` |

Bundled ChIP TF lists: `data/tf_lists/tf_list.chip_{k562,gm12878}.txt`.

## GWAS footprint flank (`extend_bp`, fps0 vs fps50)

| Layer | Default | Override |
|-------|---------|----------|
| Benchmark pipeline | `[tools.gwas_ldsc].extend_bp` and `[tools.gwas_gchromvar].extend_bp` = **0** (fps0) | Set `50` in `config.global.toml` for fps50 / legacy stems `*.fps50.hg38` |
| MCP LDSC | `benchmark_gwas.extend_bp: 0` in `config/config.yaml` → registry `--extend-bp {gwas_extend_bp}` | `run_ldsc(..., extra={"gwas_extend_bp": "50"})` or edit site YAML |
| MCP g-chromVAR | Uses footprint BEDs in `{footprint_dir}` as provided; pipeline export applies `extend_bp` | Stage fps0 BEDs by default; pipeline g-chromVAR staging follows `extend_bp` |

**Agent (Q-table `Q12`):** For `goal` ∈ {`gwas_ldsc`, `gwas_gchromvar`, `gwas_full`}, propose **fps0**
(`extend_bp=0`) and ask the user to confirm before submitting GWAS. Offer fps50 only when they
want parity with older published enrichment tables or an explicit flank comparison.

## Evaluate vs peak MPBS

| Metric | MCP stage | Artifact | Meaning |
|--------|-----------|----------|---------|
| **Primary** (benchmark cohort) | `evaluate` → `metrics.json` | `<work_dir>/evaluate/metrics.json` | Footprint BED ranking vs ChIP∩FIMO |
| **Secondary** (peak MPBS) | `mpbs_peak` in `mltools` | `<work_dir>/evaluate/mpbs_peak/metrics.json` | Each FIMO site in sample **peaks** scored from caller **track/table** |

### Peak MPBS in the evaluate container

Both metrics run in a container. Footprint AUPRC uses `drivers/evaluate/` inside `mltools`. Peak MPBS uses `drivers/mpbs/` in the same `mltools` image (`registry/analyses.yaml` → `mpbs_peak`). BigWig scores (ChromBPNet, scPrinter, TOBIAS, ACCESS-ATAC) may use `chrombpnet_docker.sif` when `mltools` lacks pyBigWig. The ranked objects differ: footprint intervals vs FIMO sites inside peaks.

### Mandatory ask when enabling evaluate

Before ChIP source / submit, ask which metric the user wants (see **Q10b**):

| User choice | `evaluate.metrics_axis` | MCP action | Artifact |
|-------------|-------------------------|------------|----------|
| Footprint AUPRC only | `footprint_auprc` | `run_downstream(evaluate)` | `{run_dir}/evaluate/metrics.json` |
| Peak MPBS only | `mpbs_peak` | `run_downstream(mpbs_peak)` in `mltools` | `{run_dir}/evaluate/mpbs_peak/metrics.json` |
| Both | `both` | `run_downstream(evaluate)` and `run_downstream(mpbs_peak)` | both under `evaluate/` |

MCP tools: `prompt_evaluate_metric_choice(runtime=slurm|mcp)`, `resolve_evaluate_metrics(metrics_axis)`, `explain_evaluate_vs_mpbs()`, `plan_mpbs_backend(caller)`, `run_downstream(stage="mpbs_peak")`.

When the user asks for peak MPBS:

- Do **not** equate `run_downstream(stage=evaluate)` with peak MPBS.
- Use `run_downstream(stage="mpbs_peak")`; read `mpbs_peak/metrics.json` when `status=ok`.

## ChromBPNet (not gated in MCP v1)

| Field | Catalog default |
|-------|------------------|
| `test_chroms` | chr1, chr3, chr6 |
| `valid_chroms` | chr8, chr20 |

Partial-genome smoke for ChromBPNet still uses unified prep `chroms=` only.

## User input mode (MCP Q table)

| Choice | MCP tools | Do not use |
|--------|-----------|------------|
| `call_with_registry` | `prompt_data_provenance` → `check_run_readiness` → `prepare_run` | — |
| `evaluate_external_only` | `prompt_input_mode` → `assess_external_footprint` → `prompt_evaluate_metric_choice` → `check_external_evaluate_readiness` → `plan_external_evaluate` → `run_downstream` | `prepare_run` / caller `submit_job` |

External footprint BED: absolute path on the execution host. Optional wig/bigWig beside the BED for peak MPBS (`run_downstream(stage='mpbs_peak')`). Per-TF footprint AUPRC needs `motif` or `motif_import` (or pre-built `annotations`).

## scATAC pseudo-bulk (`run_scatac_pseudobulk`)

| Choice | Default | Gate |
|--------|---------|------|
| Mode | **Ask** — do not default to merge-all | `mode=library\|by-celltype\|merge-all` |
| No barcodes / no h5ad / no barcode_map | Ask Q5b | merge-all only with `confirm_merge_all=True` |
| Cell types | Ask which CTs (or whole-library one bulk) | `by-celltype`: `cell_types=` or `confirm_cell_types=True` |
| Library whitelist | `barcodes=` | required for `mode=library` |
| BAM layout | **paired** (`pseudo_bulk.paired.bam`, bedpetobam) | `bam_layout=` + `confirm_bam_layout=True` |

## Benchmark download integrity (`verify_benchmark_download` / `fetch_benchmark_data`)

After `fetch_benchmark_data` or manual copy into `benchmark_data_dir`:

| Step | Tool / arg |
|------|----------------|
| Automated check | `verify_benchmark_download(dataset=…)` — size vs `expected_bytes`, md5 when configured, no `.part` leftovers |
| User OK | `confirm_download_complete=True` on `verify_benchmark_download`, `fetch_benchmark_data`, `plan_benchmark_preprocess`, or `run_benchmark_preprocess` |

FOODIE `K562_deaminase` / `GM12878_deaminase` ship `expected_bytes` for both FASTQ mates (catalog checksums). Truncated R2 downloads fail before `deaminase_prep`.

## Peaks (`plan_peaks_source` / `plan_peak_calling` / `run_peak_calling` / `prepare_run`)

Dedicated MACS2 tools: **`plan_peak_calling`** (preview recipe + paths) and **`run_peak_calling`** (submit biotools job → `peaks.narrowPeak`). Submission requires `confirm_peak_calling=True` or `confirm_peaks_source=True` after the user sees the plan.

MACS2 `-g` follows the run genome: `hs` for hg38/hg19, `mm` for mm39/mm10. The same value is passed to prepare-inputs and to ACCESS-ATAC's internal MACS2. Pass `genome_size` only to override it.

| Situation | Default proposal | Gate |
|-----------|------------------|------|
| User gave BAM/FASTQ/fragments, no peaks | **MACS2** on alignment | `peaks_source=` + `confirm_peaks_source=True` |
| User has peaks BED/narrowPeak | supply | `peaks=/path` (+ confirm for **deaminase / ACCESS-ATAC** and for **scATAC** when the path is an ENCODE bulk ATAC file) |
| scATAC pseudo-bulk | **MACS2** on `pseudo_bulk.paired.bam` | `peaks_source=macs2` + `confirm_peaks_source=True` (`call_peaks=True`). ENCFF346CZA / ENCFF855PCP are bulk ATAC peaks and do not auto-confirm |
| **Deaminase / ACCESS-ATAC**, no peaks | **`peaks_source=internal`** (ACCESS driver MACS2; omit `peaks=`) | Ask user first; optional `run_peak_calling` only if they choose `peaks_source=macs2` |
| **ACCESS-ATAC bias** | **`plan_access_bias`** → `bias_source=skip` (default) | No uniform k-mer fallback; `bias_source=naked` + `naked_bam=` only when user supplies enzyme-matched naked DNA |

Benchmark scATAC uses MACS2 on `pseudo_bulk.paired.bam` (the generated `*_lib_pe_bulk` sample), not the bulk ENCODE peak files listed next to the fragments. Those ENCODE files include chromosomes the pseudo-bulk compact does not (chrY); DNase2TF's `mclapply` then drops every chromosome on that worker. FOODIE `K562_deaminase` / `GM12878_deaminase` ship FASTQ/BAM only — benchmark omits peaks in TOML and uses internal MACS2 in the ACCESS job after the user confirms peaks strategy.

## Deaminase prep / pseudo-cutsite

| Stage | Default layout | Gate |
|-------|----------------|------|
| `run_deaminase_prep` | paired-end `filtered.bam` (FASTQ pair) | `confirm_bam_layout=True` |
| `run_pseudocutsite` | **paired** synth BAM (`pseudo_cutsite.paired.bam`) | `bam_layout=` + `confirm_bam_layout=True` |

Matches paired pseudo-BAM / MACS2 BAMPE / RGT-HINT `--paired-end` conventions.

## Method settings (`plan_method_config` / `prepare_run`)

Every footprint caller has a table of algorithm defaults in `mcp_footprint/method_config.py`.

| Rule | Behavior |
|------|----------|
| Show the table | `plan_method_config(caller)` |
| Do not interview | Do not ask the user to pick each key |
| Accept defaults | `confirm_method_config=True` |
| Edit | `method_config={changed keys only}` plus `confirm_method_config=True` |

Wellington defaults are `-fdr 0.01 -fp 11,26,2 -sh 35,36,1` (widths 11–25 bp step 2, shoulder 35). Confirmed values are written to `{run}/method_config.env` and sourced by the driver.

## scPrinter offline cache (cold start)

| Step | Agent action |
|------|----------------|
| Blocker from readiness | If `next_steps` tool is **`bootstrap_scprinter_offline_cache`**, follow [scprinter_cold_start_orchestration.md](scprinter_cold_start_orchestration.md) |
| Prerequisite | User/staging provides Apptainer + **`scprinter.sif`** in `containers_dir` (MCP does not install) |
| Submit | `bootstrap_scprinter_offline_cache(cache=…, submit=True)` on networked login; one Slurm status check |
| Site config | After success, point offline scPrinter cache dirs at the same `cache` path |
| Top-up only | Six core files missing, indexes present → `ensure_scprinter_cache(fetch=True)` |

## Agent rule

Questions stay on until the user explicitly says they do not need that one. Pass that gate in `waived_gates` on the call that should skip it. The server does not write or read `config/confirmation_policy.json`, and the next call asks again unless it passes the same list. `skip_*` does not waive a question. Pass `confirm_*=True` only after the user agrees in this turn. The CLI keeps the session record (`record`) and the step heartbeat (`heartbeat`) on in that process. Pass `record` or `heartbeat` in `waived_gates` on that call only when the user says they do not need that one. When a workflow finishes, call `record_agent_session` (show `table_a` / `table_b`, then `confirm=True`). The call returns the record and does not write `config/mcp_session_record.json`. When `run_dir` is set, a copy may be written only under that run directory.

- Before the complete plan is shown, do not ask the user to confirm any workflow run. The only earlier confirmation is permission to download missing demo inputs. That download does not confirm the plan.
- One agreement on the complete plan covers creating directories, pulling images, installing the environment, downloading reference data and any other download, and submitting the job. Pass the matching confirm flags from that agreement. Do not ask those separately, and do not ask again.
- Naming a caller does not confirm the run. Every plan, demo or not, starts with the What this run is table (`what_this_run_is.markdown_table`); keep every row. Then show `downloads_and_prep.markdown_table`, the unconfirmed plan, and the time reference. Environment setup and preprocessing are two different major steps. List only steps that will run. A finished or skipped step is not listed. In that same turn, demo or not, the plan is complete only with the Q question table (Table A, `Q1`–`Q21`) and the E question table (Table B, every E row or an empty table). Then stop so the user can confirm execution or request a change.
- Always show `plan_genome_scope` choices; confirm full or partial before `prepare_run`.
- Show `plan_method_config` and wait for confirmation. Do not ask for each parameter. Ask again on the next run unless they waived `method_config`.
- **Do not** ask MILLIPEDE for train/test when mode is unsupervised (catalog default).
- Prefer catalog defaults above whenever injecting defaults into `extra=`.
- **GWAS:** default **fps0** (`extend_bp=0`); confirm with the user per **Q12** before LDSC/g-chromVAR.
- **scATAC:** never call `run_scatac_pseudobulk` with implicit merge-all; if barcodes are missing, ask the user and confirm cell types.
- **BAM layout:** before pseudo-bulk or pseudo-cutsite prep, show `bam_layout_plan` (default **paired**); submit only with `confirm_bam_layout=True`.
- **Peaks:** if no peaks file, call `plan_peaks_source` — ask supply vs MACS2 before `prepare_run` or pseudo-bulk submit. For scATAC, do not pass bundled ENCODE bulk ATAC peaks (`ENCFF346CZA`, `ENCFF855PCP`) unless the user confirms `peaks_source=supply`; the benchmark peak set is MACS2 on the pseudo-bulk BAM.
- **scPrinter empty cache:** orchestrate cold start per [scprinter_cold_start_orchestration.md](scprinter_cold_start_orchestration.md); do not use `ensure_scprinter_cache` alone for greenfield.
- **Reference repair:** show the path audit, then `repair_reference_paths(confirm_repair=True)`.
- **GWAS traits:** show the trait table, then `plan_gwas_trait_scope(confirm_trait_scope=True)`.
- **Autonomous config:** show `config_audit`, then `plan_autonomous_workflow(confirm_autonomous_config=True)`.
- **Autopilot:** after that audit is confirmed, `run_autonomous_workflow(confirm_autopilot=True)`.
