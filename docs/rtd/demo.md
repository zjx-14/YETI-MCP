# Demo

## Dataset and method category

The demo has six runs. Each one pairs a dataset with a method category. The datasets are bulk ATAC-seq, scATAC, and BMMC. The method categories are motif-agnostic and motif-informed. Running one of them downloads that data from [Zenodo](https://zenodo.org/records/24527093) and pulls the container image for the caller that runs.

| Dataset | Method category |
| --- | --- |
| Bulk ATAC-seq, GM12878, chr19 | Motif-agnostic |
| Bulk ATAC-seq, GM12878, chr19 | Motif-informed |
| scATAC, GM12878, chr19 | Motif-agnostic |
| scATAC, GM12878, chr19 | Motif-informed |
| BMMC scATAC, chr19, cell types Ery, Mono, and HSC | Motif-agnostic |
| BMMC scATAC, chr19, cell types Ery, Mono, and HSC | Motif-informed |

## Demo run

The finished run below is the bulk ATAC-seq demo using motif-agnostic methods.

`{IP}` is the SSH host, `{slurm partition}` is the Slurm partition, and `{your work directory}` is the absolute work directory on that host. `{task id}` is the task, and `{context id}` is the context. `{progress job}`, `{calling job}`, `{motif job}`, and `{peakseq job}` are the Slurm job ids. `{config file}` is the site file written for this run.

The replies are what the model showed after it read the tool return.

:::{container} yeti-msg yeti-user
<p class="yeti-who">User · 1</p>

I want to use YETI-MCP to do footprinting. I want to run demo on {IP}, use bulk data and motif-agnostic method, run use {slurm partition} partition and work directory {your work directory}.
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">Agent · 1</p>

The bulk demo is planned on `{IP}` (Slurm, partition `{slurm partition}`, work directory `{your work directory}`). The balanced motif-agnostic ranking names DNase2TF. Nothing has been submitted.

Motif-agnostic ranking for this GM12878 ATAC-seq library (2,408,718 reads, balanced weights accuracy 0.60, robustness 0.20, time 0.10, memory 0.10). Integrated Score is shown and is not part of the score. Wall time and peak memory are estimates for this library.

| Rank | Caller | Preference score | Integrated Score | Estimated wall | Estimated peak memory |
| --- | --- | --- | --- | --- | --- |
| 1 | DNase2TF | 0.7000 | 14.5 | 0.0595 h | 4.9333 GiB |
| 2 | RGT-HINT | 0.6875 | 14.375 | 1.2865 h | 1.6886 GiB |
| 3 | Neph | 0.5875 | 11.75 | 0.155 h | 10.246 GiB |
| 4 | scPrinter | 0.5562 | 11.25 | 72.5176 h | 32.8102 GiB |
| 5 | Wellington | 0.5406 | 11.5625 | 12.9125 h | 3.798 GiB |
| 6 | ChromBPNet | 0.5375 | 10.125 | 0.7662 h | 15.8429 GiB |
| 7 | Footprint-tools | 0.4657 | 7.3125 | 0.044 h | 1.1357 GiB |
| 8 | ACCESS-ATAC | 0.4250 | 9.125 | 0.9786 h | 3.7495 GiB |

What this run is:

| Item | Value |
| --- | --- |
| Caller | DNase2TF (motif-agnostic, balanced ranking) |
| Assay | ATAC-seq |
| Genome | hg38, fixed by this demo |
| Cell line | GM12878 |
| Region | chr19:0-58617616 |
| Library | 2,408,718 reads, about 5% of the published full GM12878 library |
| Shift | raw BAM (pre_shifted 0), so +4/−5 is applied once |
| Peaks | supplied narrowPeak, not called in this plan |
| Motifs | CTCF, CEBPB, BCL11A |
| Stages | footprint calling, then motif annotation |
| Left out | footprint evaluation, LDSC, g-chromVAR, and full GWAS |

Where it runs: SSH to `{IP}`, Slurm partition `{slurm partition}`, Apptainer, work directory `{your work directory}`. The host is registered. SSH has not been checked yet.

Downloads and preparation:

| Item | Status | Run step |
| --- | --- | --- |
| mini_reference | already present, skip | no |
| bulk | already present, skip | no |
| fimo_chr19 | already present, skip | no |
| sync_drivers | needed | yes |
| ensure_references | needed | yes |
| build_peakseq_mapdir | needed | yes |
| dnase2tf | already present, skip | no |
| biotools | already present, skip | no |

`ensure_references` does not download the full hg38 genome. The chr19 reference is the mini_reference package already on the execution host. `build_peakseq_mapdir` builds the PeakSeq reference DNase2TF needs. Its row is estimated at 1 minute because the region is about 2% of the genome; the unscaled reference for that build is 1 hour.

Step schedule. Sign-off total 44 min (`grand_total_hours` 0.738). Environment setup 34 min (0.569 h). Calling and motif annotation 10 min (0.169 h). Queue time is excluded.

| Step | Estimated time |
| --- | --- |
| plan_workdir | 3 min |
| plan_setup_environment | 3 min |
| run_setup_environment | 3 min |
| sync_drivers | 6 min |
| check_run_readiness | 6 min |
| ensure_references | <1 min |
| build_peakseq_mapdir | 1 min |
| prepare_run | 6 min |
| run_downstream | 3 min |
| submit_job | 3 min |
| validate | <1 min |
| preflight | <1 min |
| prepare | <1 min |
| readlength | <1 min |
| peakseq | <1 min |
| bam2compact | <1 min |
| split_compact | <1 min |
| dnase2tf | <1 min |
| merge_beds | <1 min |
| summary | <1 min |
| Motif annotation | 7 min |

Caller sub-steps share one fitted wall of 0.0595 h (about 4 min) and a fitted peak memory of 4.9333 GiB. Motif annotation is 7 min for 3 TFs.

Overall progress: `[░░░░░░░░░░░░░░░░░░░░]` 0% whole task, Setup → Calling → Motif annotation, about 44 min left. Current step: `[░░░░░░░░░░░░░░░░░░░░]` 0% Setup, about 34 min left.

The reply asks for one confirmation. That agreement records the work directory, creates the workspace, checks the cluster, and runs setup through the Slurm submit.
:::

:::{container} yeti-msg yeti-user
<p class="yeti-who">User · 2</p>

yes
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">Agent · 2</p>

Setup first stopped because the execution host cannot read the site file `mcp-footprinting-agent/config/site/workstation.example.yaml`. The error is `configuration fingerprint is empty`. The retry points `execution.config_file` at `{your work directory}/config/{config file}` and continues.

The plan is then confirmed and setup on `{IP}` has finished. Slurm job `{progress job}` on partition `{slurm partition}` carries the rest of the run: Setup → Calling → Motif annotation. A second setup job was not started.

`{your work directory}` is confirmed, and the workspace directories are in place. Apptainer 1.4.5 is on the host. The DNase2TF and biotools images are already there. Hosted reference download was skipped because this chr19 demo has nothing further to fetch. PeakSeq reference build is Slurm job `{peakseq job}`.

Overall progress: `[███████████████░░░░░]` 77.1% whole task, Setup → Calling → Motif annotation, about 28 min left. Current step: `[░░░░░░░░░░░░░░░░░░░░]` 0% Calling, about 4 min left.

Motif annotation is still ahead, about 7 min. Queue time is excluded. The driver keeps going through the report unless that job fails.
:::

:::{container} yeti-msg yeti-user
<p class="yeti-who">User · 3</p>

check states
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">Agent · 3</p>

Slurm job `{progress job}` on `{slurm partition}` has finished successfully. It is not still running. Calling and motif annotation are both marked done.

Overall progress: `[████████████████████]` 100% whole task, Setup → Calling → Motif annotation, about 15 min left. Current step: `[████████████████████]` 100% Motif annotation, Slurm finished.

| Phase | State |
| --- | --- |
| Setup | done |
| Calling | done, Slurm finished |
| Motif annotation | done, Slurm finished |

The 15 minutes are the estimates still attached to four setup rows the checkpoint marks pending: `run_setup_environment` (3 min), `prepare_run` (6 min), `run_downstream` (3 min), and `submit_job` (3 min). The setup record itself is done, and `build_peakseq_mapdir` is done. No new job was started.
:::

The HTML report for this run is below. Its panels are drawn from `footprints.bed` and `motif/tf_overlap_counts.tsv`.

```{raw} html
<p><a href="_static/report.html">Open the HTML report</a></p>
<iframe src="_static/report.html" title="Bulk ATAC-seq, motif-agnostic" style="width:100%; height:48rem; border:1px solid #DEE2E6;"></iframe>
```

## Run record

| Record | Value |
| --- | --- |
| Task | `{task id}` |
| Context | `{context id}` |
| Assay | ATAC-seq |
| Cell line | GM12878 |
| Genome | hg38, fixed by the bulk demo, then restricted to `chr19:0-58617616` |
| Caller family requested | Motif-agnostic, balanced ranking (`goal=footprint_motif`) |
| Caller executed | DNase2TF |
| Executor | SSH `{IP}`, Slurm partition `{slurm partition}`, Apptainer 1.4.5 |
| Work directory | `{your work directory}` |
| Run directory | `{your work directory}/runs/DNase2TF` |
| Progress job | Slurm `{progress job}`, name `yeti-progress`, `COMPLETED`, exit `0:0`, elapsed 3 min 3 s |
| Calling job | Slurm `{calling job}`, name `fp_dnase2tf`, `COMPLETED`, exit `0:0`, elapsed 1 min 34 s |
| Motif job | Slurm `{motif job}`, name `fp_motif`, `COMPLETED`, exit `0:0`, elapsed 3 s |
| PeakSeq reference job | Slurm `{peakseq job}`, name `fp_peakseq_mapdir`, `COMPLETED`, exit `0:0`, elapsed 27 s |

The readable execution log is `{task id}.md`. The same calls are in the sibling `.detail.jsonl`, and the settings for each call are in `.config.jsonl`. The copy written before the work directory existed is under `~/.cache/yeti-mcp/<installation>/logs/`. The same Markdown is on the execution host at `{your work directory}/_workspace/logs/`. The log has 15 footprint-tool sections. It does not copy the sentences typed in the client. Those sentences are the user turns in Demo run.

## How the workflow ran

These steps are the ones in the execution log or in a Slurm record.

1. Open the task. `context_resolve` creates `{task id}`. The objective stored on the task is the bulk demo, motif-agnostic, on `{IP}`, partition `{slurm partition}`, work directory `{your work directory}`.
2. Plan without a caller. `plan_request(scenario=bulk)` reads the published bulk configuration. The next tool named there is `recommend_caller`.
3. Rank motif-agnostic callers. `recommend_caller` uses assay ATAC-seq, goal balanced, CPU, `gpu_available` false, cell line GM12878, `n_reads` 2408718, `n_tfs` 3. `suggested_caller` is DNase2TF.
4. Plan with that caller, still unconfirmed. A second `plan_request` sets caller DNase2TF and strategy `motif-agnostic`.
5. Register the host. `use_execution_host` sets mode ssh, executor `hpc`, scheduler slurm, partition `{slurm partition}`, and the work directory above.
6. Confirm. A third `plan_request` uses `confirm=True`. `frozen_plan_revision` is 1. The order is Setup → Calling → Motif annotation.
7. Work directory. `plan_workdir` with `confirm_workdir=True` and `confirm_create_dirs=True` records `{your work directory}`. `directory_exists` is true. `workspace_init.created` is true.
8. Environment inventory. `plan_setup_environment` probes Apptainer 1.4.5 on the execution host.
9. Setup attempt that fails. Call 9 in the log, `run_setup_environment`, status failed, elapsed 3.2239 s. No scientific attempt is opened.
10. Setup that finishes. Call 14, `run_setup_environment`, status ok, elapsed 95.7481 s. Inside that orchestration, `sync_drivers` and the second `check_run_readiness` succeed, `ensure_references` is skipped, and `build_peakseq_mapdir` submits `{peakseq job}`. The returned next step is Slurm `{progress job}`.
11. Calling. `{your work directory}/runs/DNase2TF/slurm.{calling job}.out` ends with `[dnase2tf-merge] FDR=0.01 dnase2tf_footprints_fdr0.010000.bed -> .../footprints.bed (57289 rows)`. sacct elapsed is 1 min 34 s. `_setup/execution_record.json` records the caller stage done, estimated 0.0595 h, actual 0.033585 h by `serial_sum`, `slurm_state` `COMPLETED`. The sacct elapsed and the 0.033585 h field are different measurements. Both stay as recorded.
12. Motif annotation. `motif/slurm.{motif job}.out` records 3 TFs, 57,289 MAIN_CHR rows from `footprints.bed`, 20,565 footprints written to `motif/footprints_scored.bed`, and 1,532 of those 20,565 annotated. sacct elapsed is 3 s.
13. Report files on disk. `runs/DNase2TF/RUN_REPORT.md`, `summary.html`, and `notebook/report.ipynb` (15 cells). The report's unit table still says status `staged`, job not recorded, and "No figures to show." The BED, `footprints.summary.json`, and the Slurm jobs are the execution evidence.

Older Slurm logs remain in `runs/DNase2TF` and `runs/DNase2TF/motif`. Jobs `{calling job}` and `{motif job}` are this task.

## Results

`footprints.summary.json` records caller `dnase2tf`, 57,289 footprints, 0 malformed rows, median width 15 bp (mean 16.45, range 6–30, p90 29), total width 942,643 bp, one chromosome. Every interval in `footprints.bed` is on chr19. The score is `abs(DNase2TF p/score)` in BED column 5. A higher score is a stronger call. QC status is `ok`.

Those fields are filled from the BED and written next to it.

Of the 57,289 scores, 44 are non-finite. The maximum among the finite scores is 31.486019. With non-finite values sorted last, the median of the score column is 4.370615, the first quartile is 3.775097, and the third quartile is 5.4066.

| File | Meaning |
| --- | --- |
| `footprints.bed` | Merged calls at FDR 0.01, 57,289 rows |
| `footprints.summary.json` | Count, widths, score meaning, QC status |
| `dnase2tf_footprints_fdr0.010000.bed` | Caller BED named in the merge line that writes `footprints.bed` |
| `peaks_for_dnase2tf.bed` | 5,845 rows passed into the caller |
| `motif/footprints_scored.bed` | 20,565 intervals written for motif annotation |
| `motif/footprints_3.bed` | 20,565 intervals, three columns, no score |
| `motif/footprint_tf_annotations.tsv` | 20,565 interval rows plus a header. Column `annotated_tfs` |
| `motif/motif_summary.json` | 3 TFs ok, 1,532 footprints with a TF name |
| `motif/tf_list.effective.txt` | CTCF, CEBPB, BCL11A |
| `motif/tf_overlap_counts.tsv` | Per-TF overlap counts |
| `RUN_REPORT.md` | Report text. Task, run, elapsed, and unit job are written as not recorded |
| `notebook/report.ipynb` | 15 cells assembled from the execution record |

`motif/tf_overlap_counts.tsv`:

| TF | Status | Footprints annotated | Overlap rows |
| --- | --- | --- | --- |
| BCL11A | ok | 179 | 179 |
| CEBPB | ok | 11 | 22 |
| CTCF | ok | 1,358 | 1,448 |

The `annotated_tfs` column has 1,342 CTCF-only rows, 163 BCL11A-only rows, 11 CEBPB-only rows, and 16 rows that name both BCL11A and CTCF. Those four counts sum to 1,532, the same count as `n_footprints_with_tf`. The other 19,033 annotation rows are empty. `motif_summary.json` records `n_tfs_error` 0.

## Figures

`RUN_REPORT.md` records "No figures to show" and "No output files were recorded." `summary.html` is 5,062 bytes, the same size as `RUN_REPORT.html`, and `notebook/report.ipynb` repeats the execution record. The panels below are drawn from this run's `footprints.bed` and `motif/tf_overlap_counts.tsv`.

### Footprint length

![Footprint length distribution](demo_assets/bulk/footprint_length.png)

Width of each called interval. The filled curve is the per-base count after a 1 bp Gaussian smooth, and the black line is the median, 15 bp. Every width in this BED is between 6 and 30 bp.

### Footprint score

![Footprint score distribution](demo_assets/bulk/footprint_score.png)

BED column 5 is `abs(DNase2TF p/score)`. A higher score is a stronger call. Forty-four non-finite scores are omitted. The axis stops at 16. Nine finite scores sit above 16, and the largest is 31.486019.

### Chromosome

![Footprints by chromosome](demo_assets/bulk/chromosome_counts.png)

All 57,289 intervals are on chr19.

### Annotated motifs

![Annotated footprints by TF](demo_assets/bulk/motif_annotated.png)

Footprints that received a TF name: CTCF 1,358, BCL11A 179, CEBPB 11. CEBPB has 22 overlap rows for those 11 footprints.

The checkpoint read by `workflow_health` still lists `run_setup_environment`, `prepare_run`, `run_downstream`, and `submit_job` as pending after the Slurm jobs are `COMPLETED`. Their estimates sum to the 15 min printed on that bar. The phase bars for Setup, Calling, and Motif annotation are 100%.
