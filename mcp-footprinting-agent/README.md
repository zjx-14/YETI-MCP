# MCP Footprint Agent

A [Model Context Protocol](https://modelcontextprotocol.io) server that helps people
**choose and run TF footprint callers**. It recommends a caller from benchmark
evidence, then runs it — and downstream GWAS analyses — on the user's own data.

**Self-contained.** Every caller's container image *and* command template lives in this
repo (`registry/`). The server renders and runs those in Apptainer or Docker; it does
**not** depend on any external pipeline. The HPC is only an execution backend.

**Site paths:** shipped `config/` and operator docs are **desensitized** (no team
filesystem paths). Set `FOOTPRINT_MCP_RUNS_ROOT`, `FOOTPRINT_MCP_SSH_HOST`, and optional
`config/site/workstation-local.yaml` (gitignored) on your machine. The bundled
`vendor/benchmark_pipeline/` snapshot may still contain upstream site-specific examples;
MCP prep uses `drivers/` + parity tools under `runs_root`, not those literals.

```
MCP client (Claude / Cursor)
   │  recommend_caller · plan_peaks_source · plan_peak_calling · run_peak_calling · prepare_run · submit_job · …
   │  build_peakseq_mapdir · ensure_hint_rgtdata · bootstrap_scprinter_offline_cache · ensure_scprinter_cache
   │  run_ldsc · run_finemapping · run_gchromvar · run_gwas
   │  benchmark_caller · benchmark_scbenchmark · benchmark_naked · list_benchmark_datasets(profile=…)
   │  plot_data · plot_benchmark · plot_length_ridges · plot_method_overview · plot_accuracy_robustness_scalability · plot_gwas_enrichment · summarize_run · make_browser_tracks · …
   ▼
MCP Footprint server ── Executor (local | explicit ssh) ── scheduler none | explicit Slurm
   │  registry + benchmark            │
   ▼                                  ▼
recommendation            Apptainer / Docker container  ◄── image pulled from public repo
                          (per-tool command template)
```

## What it does

0. **Workdir** — `plan_workdir()` shows `runs_root` and derived cache/data/driver paths on the
   execution host; mutating tools refuse until the user confirms (`confirm_workdir=True`).
   Override workspace with env `FOOTPRINT_MCP_RUNS_ROOT` when starting the MCP server.
1. **Advise** — `recommend_caller(assay, depth, speed, compute, goal)` orders callers
   by frozen benchmark Integrated Score, or by one named benchmark column. Callers with no
   frozen row are not ranked.
2. **Confirm scope** — `plan_cut_shift` (Tn5), **`plan_tf_scope`** (motif-informed TF/motif
   range), and **`plan_genome_scope`** (full genome vs partial chroms; BinDNase/MILLIPEDE
   train/test hold-out). `prepare_run` refuses until each applicable gate is confirmed.
   Preferred motif scope is `scope_mode='cell_chip'` + `cell_line='K562'|'GM12878'`
   (curated ChIP∩FIMO lists under `data/tf_lists/`), not the legacy TRACE full list.
   Partial genome: pass `chroms='chr20,chr21'` — the shared prepare_inputs step subsets
   BAM+peaks for **every** caller (including Neph/PIQ). BinDNase (and MILLIPEDE only when
   `millipede_mode='supervised'`) also set `train_chroms` / `test_chroms` (prep uses their
   union). Pipeline MILLIPEDE default is **unsupervised** — no train/test prompt.
   Defaults: `docs/confirmation_defaults.md`.
3. **Run** — `prepare_run` renders the caller's container command on the user's BAM/peaks;
   `submit_job` pulls the image (on the submit host — compute nodes have no network) and
   launches it under SLURM or detached.
4. **Benchmark profiles** — three tracks matching the pipeline:
   * `benchmark_caller` — **main** (ENCODE bulk + ChIP AUPRC)
   * `benchmark_scbenchmark` — BMMC pe_bulk CTs (caller→motif[→GWAS]; replicate fan-out)
   * `benchmark_naked` — SRA naked-DNA controls (caller→motif→evaluate vs K562 ChIP)
   Filter with `list_benchmark_datasets(profile="main"|"scbenchmark"|"naked")`.
5. **User-supplied footprints** — `prompt_input_mode` (registry caller vs evaluate-only),
   `prompt_data_provenance`, `assess_external_footprint`, `check_external_evaluate_readiness`,
   and `plan_external_evaluate` (motif → evaluate → optional `mpbs_peak` via `run_downstream`).
   Does not run `prepare_run` when the user only wants benchmark-style evaluate on their BED/track.
6. **Downstream** — motif annotation, cross-caller unannotated-footprint consensus,
   **footprint AUPRC** (`evaluate` stage), **LDSC** (partitioned heritability), and
   **g-chromVAR** (needs a finemapping PIP BED) — LDSC/g-chromVAR/finemapping run in **biotools**.
   **Peak MPBS** (Hu-style secondary metric: FIMO sites in peaks scored from native
   caller tracks) is a separate stage from footprint AUPRC. Both run in `mltools`.
   MCP: `run_downstream(stage=mpbs_peak)`. HPC: `run_mpbs_peak_step` inside the
   evaluate SIF, writing `evaluate/mpbs_peak/metrics.json`. Helpers:
   `explain_evaluate_vs_mpbs`, `plan_mpbs_backend`, `describe_analysis_stage("mpbs_peak")`.
   See `registry/analyses.yaml` → `mpbs_peak` and `docs/confirmation_defaults.md`.
   Dedicated tools also cover shared reference caches: `build_peakseq_mapdir` (DNase2TF
   PeakSeq), `ensure_hint_rgtdata` (RGT-HINT rgtdata), **`bootstrap_scprinter_offline_cache`**
   (scPrinter **cold start** — full offline cache download + indexes; needs network +
   pre-staged `scprinter.sif`), and **`ensure_scprinter_cache`** (scPrinter six-file
   top-up only). Agents: [AGENTS.md](AGENTS.md) and
   [docs/scprinter_cold_start_orchestration.md](docs/scprinter_cold_start_orchestration.md).

`find_unannotated_consensus` compares motif-independent callers from one sample. It
rechecks every footprint against all accessions in the configured TRANSFAC/FIMO panel,
then emits a BED only for shared cores that remain unannotated with complete reference
coverage. For example:

```python
find_unannotated_consensus(
    runs=[
        {"caller": "RGT-HINT", "run_dir": "/data/runs/hint"},
        {"caller": "Wellington", "run_dir": "/data/runs/wellington"},
        {"caller": "DNase2TF", "run_dir": "/data/runs/dnase2tf"},
    ],
    sample="K562", assay="ATAC-seq", common_peaks="/data/peaks.bed",
    out_name="K562_unannotated_consensus", submit=True,
)
```

Pass `footprint_bed` when the canonical file is not `<run_dir>/footprints.bed`.
`annotation_dir` is optional; if supplied, its annotation TSV must correspond exactly
to that BED (normally the motif stage's `footprints_3.bed`). The result identifies
candidate unexplained footprint regions. It does not claim a new motif or TF identity.

`build_footprint_consensus` merges **any registry callers** on the same sample into a
convinced-footprint BED (`consensus_footprints.bed`, column 5 = caller support). Use it
after parallel caller runs, then `run_downstream(stage='motif')` → `evaluate` / LDSC /
g-chromvar on that BED (or `plan_footprint_consensus_evaluate` for the step list).

```python
build_footprint_consensus(
    runs=[
        {"caller": "RGT-HINT", "run_dir": "/data/runs/hint"},
        {"caller": "DNase2TF", "run_dir": "/data/runs/dnase2tf"},
        {"caller": "ChromBPNet", "run_dir": "/data/runs/chrombpnet"},
    ],
    sample="K562", assay="ATAC-seq", common_peaks="/data/peaks.bed",
    min_methods=3, mode="cluster", out_name="K562_consensus_fp", submit=True,
)
```

## Decision axes

`recommend_caller` filters on **assay**, **compute**, and hard resource limits.
Integrated Score is the order for a comprehensive `balanced` request. A named `goal`
uses that column: accuracy, auprc, robustness, speed, or memory. An omitted
goal asks instead of assuming Integrated Score. A counted library selects measured or
interpolated runtime and memory. It does not compute a second score.

## Run the server

The monorepo launcher is `scripts/run_yeti_mcp.sh` in the repository root. It uses the shared core runtime, not a `.venv` in this directory. From the repository root, `scripts/setup_mcp_venv.sh` installs `requirements-runtime-core.lock`, then `scripts/run_yeti_mcp.sh --check` should print `identity=ok`. Point an MCP client at `scripts/run_yeti_mcp.sh` or at `./run.sh`, not at a system `python3`.

`requirements.txt` names the direct dependencies. `requirements.lock` pins those direct names. `requirements-runtime-core.lock` is the exact transitive set the shared interpreter installs (`mcp==2.3.0`, `PyYAML==6.0.3`, and the packages they import). pytest and pysam are separate locks.

## Configure the backend — `config/config.yaml`

Reference and data dependencies (Network vs Zenodo vs cluster paths): [docs/dependency_inventory.md](docs/dependency_inventory.md).

| Setting | Options | Meaning |
|---|---|---|
| `mode` | `local` (default) \| `ssh` | run here, or delegate to `yeti-hpc-slurm`. Omitted mode stays local |
| `scheduler` | `none` (default) \| `slurm` | detached `nohup`, or `sbatch`. Slurm is not implied by SSH |
| `container_runtime` | empty (default) \| `docker` \| `apptainer` | empty refuses a container command. It does not select Apptainer |
| `containers_dir` | path | where local `.sif` images live |
| `binds` | list | paths mounted into every container |
| `paths.reference_cache_dir` | absolute path | managed reference cache on the execution host |
| `references.*` | path or asset mapping | explicit path, or `{filename, url, sha256, unpack}` |

Three execution modes are explicit. The shipped file uses the first one.

**Local (default):** `mode: local`, `scheduler: none`, empty `ssh_host`, empty
`container_runtime`. Omitting a mode never opens SSH. A local config that also
sets `ssh_host` is rejected.

**Remote SSH:** `mode: ssh` and an `executor_id` (or a legacy `ssh_host`, which
is only that executor id). Footprint does not open SSH. It calls the local
`yeti-hpc-slurm` service, which owns the executor registry, SSH, file transfer,
and Slurm. If that service is unavailable, the call fails and is not run on
this machine. `scheduler` may stay `none`, and `container_runtime` may stay
empty. SSH does not imply Slurm or Apptainer. Filesystem checks run on the
selected executor. Autopilot's phase loop stays in this process. Remote
shell commands, file transfer, and scientific jobs go through yeti-hpc-slurm.
The remote host does not need Footprint, the `mcp` package, or a Supervisor
runtime. An empty `executor_id` does not select the HPC default executor.

**HPC:** remote SSH plus `scheduler: slurm`, a `slurm.partition`, and
`container_runtime: apptainer`. Copy `config/site/hpc.example.yaml` into a
private config and replace the host, partition, and `runs_root`. That example
is not loaded unless `FOOTPRINT_MCP_CONFIG` points at it. Names in the example
are placeholders for one site, not part of the server.

A local process does not SSH and does not call `sbatch`. Slurm requires an
explicit `execution.slurm.partition`; an empty partition is rejected before
`sbatch`. Docker is the same kind of opt-in as Apptainer: set
`container_runtime: docker` or merge `config/site/docker.example.yaml`.
Direct `sbatch file.sbatch` is not a supported entry point, because Slurm can
accept it onto the default partition before the script runs. Submit through
the MCP executor with an explicit partition.

The same MCP process can switch without editing YAML. Environment variables
override `execution.*` at startup:

| Env | Config key |
|---|---|
| `FOOTPRINT_MCP_MODE` | `execution.mode` |
| `FOOTPRINT_MCP_EXECUTOR_ID` | `execution.executor_id` (sent to yeti-hpc-slurm) |
| `FOOTPRINT_MCP_SSH_HOST` | `execution.ssh_host` (legacy executor id only) |
| `FOOTPRINT_HPC_EXECUTORS_FILE` | executor registry passed to the HPC service. Default `~/.cache/yeti-mcp/executors.local.json`. A path inside the checkout is not used. |
| `FOOTPRINT_MCP_SCHEDULER` | `execution.scheduler` (`local` → `none`) |
| `FOOTPRINT_MCP_CONTAINER_RUNTIME` | `execution.container_runtime` |
| `FOOTPRINT_MCP_DOCKER_REGISTRY_MIRROR` | `execution.docker_registry_mirror` (Docker Hub pull rewrite) |
| `FOOTPRINT_MCP_CONFIG` | config file (template: `config/site/workstation.example.yaml`; private: `workstation-local.yaml`) |
| `FOOTPRINT_MCP_USER_REGISTRY` | user method overlay file(s)/dir(s) (default `registry/user_tools.yaml`) |
| `FOOTPRINT_MCP_USER_IMAGES` | user image manifest (default `registry/user_images.yaml`) |
| `FOOTPRINT_MCP_RUNS_ROOT` | absolute `paths.runs_root` outside the checkout. Empty until the user names one; `plan_workdir` stores it in the conversation config |

Per-call, `submit_job(..., run_now=true)` still launches with nohup on the
already-configured host (it does not move work from Apptainer/SSH to Docker).

By default the cache is `{runs_root}/_references`, so SSH/Slurm runs see the same
files from login and compute nodes. The shipped hg38, JASPAR 2026,
chromosome-size, and ENCODE-blacklist URLs were
checked before inclusion. Run `ensure_references()` to download missing managed
files on the execution host. Downloads are atomic and pinned SHA-256 values are
verified. Large or derived directory resources intentionally have no invented
URL; `ensure_references()` reports them as `needs_source`.

For an offline cluster, pack a populated reference cache into an archive, publish
it, and add its HTTPS URL and SHA-256 under `reference_bundle`. Then call
`install_reference_bundle()`. The MCP verifies the archive and rejects unsafe
tar/zip paths before extraction.

## Add or fix a tool — `registry/tools.yaml`

Each caller is fully declarative: a pullable **container** (`apptainer.pull` /
`docker.image`), its **inputs**, and the **command** template(s) rendered with
`{bam} {peaks} {outdir} {threads} {genome} {genome_fasta} {motif_db} {chip_bed} {tf} {drivers}`.
Downstream analyses live the same way in `registry/analyses.yaml`.

> Shipped commands are marked `command_status: template` — adjust each to match your
> published container's actual CLI before trusting results. Image refs point at
> `yetifootprint/*` placeholders; set them to your public repo.

## Footprint-length ridges

`list_figure_panels` is the driver catalog: a panel is drawn only when that catalog names a driver. Length ridges cover Supplementary Figs. 17–19. `plot_interval_jaccard` draws the full-page named squares for Supplementary Figs. 32 and 33.

`plot_length_ridges` draws the length distributions used in Supplementary Fig. 17–19.
`layout="grid"` is one column per condition and one ridge per method (SF17 assays,
SF18 CD34 cell types). `layout="ranked"` is one method, with groups ordered by
footprint count (SF19 cell types and brain regions). Pass `methods` with one name
to draw only that caller. Input is a histogram TSV (`length_bp`, `n`, and `panel` /
`method` or `cell_type`) or BED specs `PANEL:METHOD=path`.

## Draw the paper figures

`plot_method_overview`, `plot_accuracy_robustness_scalability`, and `plot_gwas_enrichment` draw the
manuscript figures by running the benchmark repo's own scripts from
`paths.analysis_root` (or `FOOTPRINT_MCP_ANALYSIS_ROOT`) inside the `biotools` image.
Nothing is copied or re-implemented, so an edited figure script is exactly what gets
drawn; those scripts need only matplotlib + numpy. Set the path to your `analysis/`
tree on the execution host, or leave it empty and the tools refuse with a setup hint.

```yaml
paths:
  analysis_root: /path/to/benchmark/analysis
```

| Tool | Draws | Choose |
|------|-------|--------|
| `plot_method_overview` | property table + visual cards, agnostic/informed occupancy heatmaps | `variants=["table","visual","agnostic_heatmap","informed_heatmap"]` |
| `plot_accuracy_robustness_scalability` | caller ranks for accuracy, robustness, scalability, and Integrated Score | `assay=[…]`, `variants=["stripe","notext","ai",…]`, `replot_from_metrics=True` |
| `plot_gwas_enrichment` | LDSC / g-chromVAR / −log10(P) trait × cell-type enrichment heatmaps and companions | `kinds=["ldsc","gchromvar","pvalue","scbenchmark","multimethod","boxplot"]` |

Every tool writes under `{runs_root}/{out_name}/`, returns the figure paths, and takes
`download_local=True` (+ `local_dir`) to copy them back for inline viewing.
`plot_accuracy_robustness_scalability(replot_from_metrics=True)` (the default) needs only the
`{assay}_accuracy_robustness_scalability_metrics.tsv` in that directory, so it redraws without re-running
anything upstream.

## Bring your own method — `registry/user_tools.yaml`

You do not have to edit the shipped registry to add a caller. Provide a **complete,
runnable** method in an overlay file and point it at **your own image**:

* `registry/user_tools.yaml` — method overlay (override: `FOOTPRINT_MCP_USER_REGISTRY`,
  a file or a directory of `*.yaml`). See
  [`registry/user_tools.example.yaml`](registry/user_tools.example.yaml).
* `registry/user_images.yaml` — your image refs / `.sif` paths, aliases, and Docker
  mirror (override: `FOOTPRINT_MCP_USER_IMAGES`). See
  [`registry/user_images.example.yaml`](registry/user_images.example.yaml).

An overlay entry uses the **same schema as `registry/tools.yaml`** and must satisfy the
standard contract: declare `inputs.required: [bam, …]`, write `{outdir}/footprints.bed`
(`outputs.footprints: footprints.bed`), name a container image, and use only placeholders
the renderer supplies. It may inline the container or reuse a named one:
`container: {from_manifest: <name>}`.

| MCP tool | Purpose |
|---|---|
| `validate_custom_method(name, definition)` | Dry-run the contract check; nothing is written. |
| `register_custom_method(name, definition, confirm=True)` | Validate, then write the overlay. |
| `unregister_custom_method(name, confirm=True)` | Remove a user method. |
| `user_method_status()` | Overlay files, registered methods, contract problems. |
| `compare_methods(...)` | Side-by-side table: shipped (baked catalog) vs user methods. |

A user method runs through the **same** `prepare_run` → `submit_job` → motif/evaluate path
(timing + footprint AUPRC); no per-method parameter table is required, though a method may
declare `method_knobs` to expose its own tuning keys through `plan_method_config`.
User methods are **never auto-recommended** — `recommend_caller` excludes them unless
`include_custom=True` — so they cannot silently displace a benchmarked caller, but they
stay runnable by name and visible in `list_callers` / `compare_methods`.

## Driver code lives here, not in the images — `drivers/`

The container images are **environment-only** (interpreters + libraries) and stay
unchanged. Glue/driver scripts live in `drivers/` and are **bind-mounted read-only**
into every container at `{drivers}` (`execution.drivers_mount`, default `/opt/mcp_drivers`).

Every ported caller has a `drivers/<tool>/` entrypoint that orchestrates the tool's
real chain and writes the canonical `footprints.bed`. What the image supplies varies:

- **Package-CLI tools** (RGT-HINT, TOBIAS, Wellington, footprint-tools, ChromBPNet) — the
  driver calls console commands (`rgt-hint`, `TOBIAS`, `chrombpnet`, …) already in the image.
- **Glue tools** (DNase2TF, PIQ, CENTIPEDE, BinDNase, MILLIPEDE, FLR) — the vendored
  R/Python the tool needs is shipped here and bind-mounted in.
- **Downstream stages** (`motif`, `unannotated_consensus`, `evaluate`, `ldsc`, `gchromvar`, `finemapping`) all
  run in `biotools`; see `registry/analyses.yaml`.

Workflow: edit `drivers/<tool>/…` → `sync_drivers` (rsyncs to the exec host) → resubmit.

If the execution host does not provide Apptainer, `plan_apptainer_environment(probe=True)`
reports `needs_install`. Then call `install_remote_apptainer(version="1.4.5")`.
Install location is **`$HOME/.local/apptainer/`** (symlink **`$HOME/.local/bin/apptainer`**), **not** `paths.runs_root` / MCP workdir.
**macOS (Apple Silicon):** the installer is Linux-only; use Docker runtime locally or SSH to the cluster for Apptainer.
It installs a pinned, unprivileged, relocatable build under `~/.local/apptainer/1.4.5`
and links it at `~/.local/bin/apptainer`. A matching install is reused. Pass
`hello_world_tar=/absolute/path/hello-world.tar` to build and run an offline
Docker archive as an installation smoke test.
No image rebuild. Stubs ship failing loudly ("NOT YET PORTED") until you drop real code
in; see `drivers/README.md`.

## Bring your own benchmark

Recommendations are data-driven. Drop real results into `data/benchmark_results.json`
(one record per `caller × assay × depth`, `metrics` + `source: measured`); ranking then
uses them automatically. Schema: `mcp_footprint/benchmark.py`.

## Layout

```
mcp_footprint/     server.py (tools/resources), recommender, registry, benchmark, executor, runs
registry/tools.yaml      callers: container + command templates + profile
registry/analyses.yaml   downstream analysis command templates
data/benchmark_results.json  measured metrics that drive ranking (placeholder by default)
config/config.yaml       backend + references
agent/                   legacy prototype, delegates to mcp_footprint
```
