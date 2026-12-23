# Run readiness (MCP agent)

Before `prepare_run` / `submit_job`, the agent should confirm **data**, **shared references**, and **execution environment** on the SSH/local backend — not on the laptop running Cursor.

## Request plan (first)

1. Confirm input mode, assay, goal, caller, genome, and data source. `apply_omitted_plan_defaults` does not fill an omitted genome or data source, and it does not read `config.genome` or `references.genome_fasta`. `draft_request_plan` then returns `ok: false` and `needs_confirmation` until both are present. A user-supplied genome must be `hg38`, `hg19`, `mm39`, or `mm10`. `GRCh38`, `GRCh37`, `GRCm39`, and `GRCm38` are aliases of those four. Any other token stays unresolved and is not replaced with hg38. An `input_profile` may suggest a candidate assembly, but `confirm=True` still fails until the user passes that genome. `prepare_run` refuses an omitted genome and does not substitute the configured FASTA. Data source must be one of `user_paths`, `encode_search`, `sra_search`, or `benchmark_template`. Example: `plan_request(input_mode="call_with_registry", data_source="user_paths", assay="ATAC-seq", genome="hg38", goal="footprint_only", caller="RGT-HINT")`. A demo may pass `scenario` so the published manifest supplies the fields that scenario already records, including its genome. Do not omit genome expecting hg38, and do not omit data source expecting the benchmark template. Use `user_paths` only when the user already gave BAM, peaks, or fragments.
2. `plan_request(...)` with `confirm` omitted shows What this run is (`what_this_run_is.markdown_table`) every time, then `downloads_and_prep.markdown_table`, the plan, and `setup_steps`. Environment setup and preprocessing are two different major steps. `setup_steps` lists only steps that will run. A finished or skipped step is not listed. Show the Q question table (Table A, every Q1–Q21 row) and the E question table (Table B, every E row or an empty table) in that same turn, demo or not. Then stop so the user can confirm execution or request a change. Pass `confirm=True` only after the user confirms that complete plan.
3. Configure the environment and download data only for the steps on that list.

## Workdir (after the plan)

1. `plan_workdir()` — show `workdir.runs_root`, `reference_cache_dir`, `benchmark_data_dir`, `drivers_dir`, and any warnings.
2. User explicitly OKs the workspace (quota, cluster path, bind mounts).
3. `plan_workdir(confirm_workdir=True)` or pass `confirm_workdir=True` on the first `prepare_run` / `fetch_benchmark_data` / `benchmark_*` call.

Mutating tools ask for confirmation with `needs_confirmation` until step 3. A missing confirmation asks the user. It does not start submit, pull, or mkdir. **Heavy remote probes** also wait: `inspect_inputs(...)` and `check_images(probe=True)` return `needs_confirmation` until workdir is confirmed (use `check_images(probe=False)` or `plan_container_images` for path planning only). `server_config()` includes `workdir_needs_confirmation`.

## Automated remediation (audited)

After a structured failure (`ok: false` with `next_steps` / `missing`):

1. `plan_remediation(last_tool=..., last_result={...}, caller=..., bam=..., genome=...)`
   — filters steps to the confirmed `plan_request` `setup_tools`; probe steps are
   `auto_executable`, mutating steps stay `manual_steps`.
2. User OK or `waive_confirmations(['auto_remediate'])`, then
   `run_remediation(steps=..., plan_fingerprint=..., confirm_auto_remediate=True, dry_run=False)`.
3. Audit log: `~/.cache/yeti-mcp/records/remediation_audit.jsonl` (override with `FOOTPRINT_MCP_REMEDIATION_AUDIT`). The override must be outside this checkout.

Does **not** bypass `needs_confirmation`, `needs_input`, checksum failures, or runtime drift.

## Tool

`check_run_readiness(caller, bam=..., peaks=..., assay=..., genome=hg38|hg19|mm39|mm10, probe=True)`

Returns:

- `missing_required` — registry inputs still empty
- `paths` — batched `test -e` for placeholders the caller uses (FASTA, FIMO, rgtdata, user BAM, …)
- `warnings` — e.g. hg38 blacklist while `genome=mm39`. Auto-repairable input warnings stay warnings.
- `next_steps` — which `ensure_*` tool to run next
- `images` — caller + biotools image present under `containers_dir`
- `ask` — when a path is missing, a caller does not support the assay, motif_db or fimo_root is missing, or chromosome names or lengths conflict. The check explains the gap and asks the user. It does not replace the caller or start the run.

A missing BAM or peaks path asks the user for the file. An alignment that is not coordinate-sorted is reported to the user, and it can then be sorted with prepare_inputs or samtools sort. A peak file that parses to zero intervals is reported to the user, and peaks can then be called again with `plan_peaks_source` and `run_peak_calling`. Peak or FASTA contigs that do not match the alignment are explained, and the user is asked. Missing `motif_db` or `fimo_root` asks whether to run `ensure_references`, `ensure_fimo`, or FIMO cache staging, or asks the user to provide the path. A caller that does not support the assay asks the user to choose again.

## External footprint BED / track (no registry caller)

1. `prompt_input_mode` → user chooses `evaluate_external_only`
2. `assess_external_footprint` — path probe + BED sample + `questions_for_user`
3. `prompt_evaluate_metric_choice` + `check_external_evaluate_readiness`
4. `plan_external_evaluate` (after `confirm_external_evaluate` and `confirm_metrics_axis`)
5. `run_downstream` per planned `steps` (motif → evaluate → optional mpbs_peak)

Do **not** call `check_run_readiness` / `prepare_run` for evaluate-only external outputs.

## Typical sequence (registry caller)

0. `plan_request` → user confirms the path → `confirm=True`
1. `plan_workdir` → user confirms execution workspace
2. `check_run_readiness` — block until `ok` (or user accepts explicit gaps); run only `next_steps` that are also on `setup_steps`
3. `plan_cut_shift` / `plan_tf_scope` / `plan_genome_scope` / `plan_method_config` — user confirmations
4. `check_images` — if readiness reported missing `.sif`
5. `inspect_inputs` — optional deep BAM/peaks profile (slow)
6. `prepare_run` → `submit_job`

## Apptainer binary

When `execution.container_runtime: apptainer` (the shipped default):

1. After `plan_request` is confirmed, `plan_apptainer_environment(probe=True)`.
2. If `needs_install` is true, `install_remote_apptainer(version="1.4.5")`. If `present` is already true, do not reinstall.
3. If `on_path` is false, fix the login PATH (`$HOME/.local/bin`) and probe again.
4. `check_images` still decides whether the `.sif` files are in `containers_dir`.

## Container images (Docker)

When `execution.container_runtime: docker` (see `config/site/docker.example.yaml`):

1. After `plan_request` is confirmed, `plan_docker_environment(probe=True)` — missing images on the execution host
2. User OK → `pull_container_images(confirm_workdir=True, confirm_pull=True)` for this path's images (omit `names` to pull only the confirmed plan's `union_images`)
3. Or use **`plan_setup_environment` → `run_setup_environment(confirm_setup=True, confirm_pull=True)`** and poll **`setup_health()`** for progress bars
4. `check_run_readiness` / `submit_job(ensure_image=True)` use `docker pull` via `ensure_image` (checkpoint files under `_setup/checkpoints/` when drivers are staged)

Build images locally with your existing Dockerfiles; MCP pulls registry refs — it does not run `docker build` unless you wire that separately.

## Reference staging

| Gap | MCP tool |
|-----|----------|
| Managed URL assets (e.g. mm39 FASTA) | `ensure_references(names=[...])` |
| RGT-HINT `rgtdata` / genome | `ensure_hint_rgtdata` (checked in `check_run_readiness`, `plan_method_config`, and `prepare_run`) |
| scPrinter `scprinter_data` cache (cold start) | `bootstrap_scprinter_offline_cache` — see [scprinter_cold_start_orchestration.md](scprinter_cold_start_orchestration.md) |
| scPrinter cache (six-file top-up) | `ensure_scprinter_cache` |
| Driver scripts | `sync_drivers` |
| DNase2TF PeakSeq dirs | `build_peakseq_mapdir` under reference cache |

Configured local `path:` entries are **not** re-fetched; readiness only checks existence.

## Genome builds

These rows are the reference files selected after the user has confirmed a genome token. They are not defaults for a missing genome. GWAS still requires hg38 after that confirmation; it does not fill hg38 in when the token was omitted.

- **hg38** — `references.genome_fasta` / `chrom_sizes` / `blacklist` (UCSC bigZips + Boyle-Lab hg38-blacklist.v2; `ensure_references` URLs in config.yaml)
- **hg19** — `genome=hg19` selects `genome_fasta_hg19`, `chrom_sizes_hg19`, `blacklist_hg19`, `fimo_root_hg19` (UCSC hg19 bigZips + Boyle-Lab hg19-blacklist.v2)
- **mm39** — `genome=mm39` selects `genome_fasta_mm39`, `chrom_sizes_mm39`, and `blacklist_mm39` (`mm39.excluderanges.bed` under `ENCODE_blacklist/`)
- **mm10** — `genome=mm10` selects `genome_fasta_mm10`, `chrom_sizes_mm10`, `blacklist_mm10`, `fimo_root_mm10` (UCSC mm10 bigZips + Boyle-Lab mm10-blacklist.v2). Motif scope uses the same mouse JASPAR TF list as mm39.

GWAS stages (`gwas_ldsc`, `gwas_gchromvar`, `gwas_full`) remain **hg38-only** (1000G EUR GRCh38 LD); use hg38 for those goals even when input BAMs are hg19 (lift first).

Full path list and Network vs Zenodo staging: [dependency_inventory.md](dependency_inventory.md).

See [confirmation_defaults.md](confirmation_defaults.md) for scope/shift gates that run **after** readiness.
