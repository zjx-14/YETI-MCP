# Demo

本页是一次已经跑完的 bulk ATAC-seq demo，任务 `task-aded766f1a5e4bd1a4100fef37f1268a`。要求、三轮返回和文件都来自这次任务。`{IP}` 是 SSH 主机，`{slurm partition}` 是 Slurm 分区，`{your work directory}` 是该主机上的绝对工作目录。

| 记录 | 值 |
| --- | --- |
| 任务 | `task-aded766f1a5e4bd1a4100fef37f1268a` |
| 上下文 | `ctx-45b8bea30ece4477a41484708b6a6f0d` |
| 实验类型 | ATAC-seq |
| 细胞系 | GM12878 |
| 基因组 | hg38，由 bulk demo 固定，随后限制到 `chr19:0-58617616` |
| 请求的 caller 家族 | 不依赖 motif，balanced 排序（`goal=footprint_motif`） |
| 实际执行的 caller | DNase2TF |
| 执行器 | SSH `{IP}`，Slurm 分区 `{slurm partition}`，Apptainer 1.4.5 |
| 工作目录 | `{your work directory}` |
| 运行目录 | `{your work directory}/runs/DNase2TF` |
| 进度作业 | Slurm `22293391`，名称 `yeti-progress`，`COMPLETED`，退出码 `0:0`，用时 3 分 3 秒 |
| Calling 作业 | Slurm `22293392`，名称 `fp_dnase2tf`，`COMPLETED`，退出码 `0:0`，用时 1 分 34 秒 |
| Motif 作业 | Slurm `22293419`，名称 `fp_motif`，`COMPLETED`，退出码 `0:0`，用时 3 秒 |
| PeakSeq 参考作业 | Slurm `22293383`，名称 `fp_peakseq_mapdir`，`COMPLETED`，退出码 `0:0`，用时 27 秒 |

可读执行日志是 `task-aded766f1a5e4bd1a4100fef37f1268a.md`。同一次调用的结构化记录在旁边的 `.detail.jsonl`，当时生效的设置在 `.config.jsonl`。工作目录确认之前的副本在 `~/.cache/yeti-mcp/<installation>/logs/`。同一份 Markdown 写在执行主机的 `{your work directory}/_workspace/logs/`。日志里有 15 节 footprint 工具调用。客户端里输入的句子不会抄进这份文件。那些句子是下面的用户轮次。

## 要求

打开这次任务的那句话是交互里的第一个代码框。文库大小、+4/−5 位移、motif 名单，以及当时已经在主机上的文件，都写在紧接着的那段返回里。

## 交互

返回是模型读完工具结果之后给你看的话。

```
I want to use YETI-MCP to do footprinting. I want to run demo on {IP}, use bulk data and motif-agnostic method, run use {slurm partition} partition and work directory {your work directory}.
```

Bulk demo 计划在 `{IP}` 上运行（Slurm，分区 `{slurm partition}`，工作目录 `{your work directory}`）。Balanced、不依赖 motif 的排序给出 DNase2TF。没有提交任何作业。

这次 GM12878 ATAC-seq 文库（2,408,718 reads）的不依赖 motif 排序。Balanced 权重是准确性 0.60、稳健性 0.20、时间 0.10、内存 0.10。Frozen overall 只展示，不进入分数。墙钟时间和峰值内存是这篇文库的估计。

| 名次 | Caller | 偏好分数 | Frozen overall | 估计墙钟时间 | 估计峰值内存 |
| --- | --- | --- | --- | --- | --- |
| 1 | DNase2TF | 0.7125 | 14.75 | 0.0595 h | 4.9333 GiB |
| 2 | HINT | 0.6937 | 14.5 | 1.2865 h | 1.6886 GiB |
| 3 | Neph | 0.5688 | 11.375 | 0.155 h | 10.246 GiB |
| 4 | ChromBPNet | 0.5625 | 10.625 | 0.48 h | 17.44 GiB |
| 5 | scPrinter | 0.5563 | 11.5 | 75.98 h | 15.76 GiB |
| 6 | Wellington | 0.5344 | 11.438 | 12.9125 h | 3.798 GiB |
| 7 | Footprint-tools | 0.4656 | 7.062 | 0.044 h | 1.1357 GiB |
| 8 | ACCESS-ATAC | 0.4063 | 8.75 | 0.9786 h | 3.7495 GiB |

这次运行是什么：

| 项目 | 值 |
| --- | --- |
| Caller | DNase2TF（不依赖 motif，balanced 排序） |
| 实验类型 | ATAC-seq |
| 基因组 | hg38，由这个 demo 固定 |
| 细胞系 | GM12878 |
| 区域 | chr19:0-58617616 |
| 文库 | 2,408,718 reads，约为已发表完整 GM12878 文库的 5% |
| 位移 | 原始 BAM（pre_shifted 0），因此 +4/−5 只施加一次 |
| Peaks | 提供的 narrowPeak，这次计划不调用 peak |
| Motifs | CTCF、CEBPB、BCL11A |
| 阶段 | footprint calling，然后 motif 注释 |
| 不包含 | footprint 评估、LDSC、g-chromVAR 和完整 GWAS |

运行位置：SSH 到 `{IP}`，Slurm 分区 `{slurm partition}`，Apptainer，工作目录 `{your work directory}`。主机已登记。SSH 当时还没有检查。

下载和准备：

| 项目 | 状态 | 是否作为运行步骤 |
| --- | --- | --- |
| mini_reference | 已在磁盘上，跳过 | 否 |
| bulk | 已在磁盘上，跳过 | 否 |
| fimo_chr19 | 已在磁盘上，跳过 | 否 |
| sync_drivers | 需要 | 是 |
| ensure_references | 需要 | 是 |
| build_peakseq_mapdir | 需要 | 是 |
| dnase2tf | 已在磁盘上，跳过 | 否 |
| biotools | 已在磁盘上，跳过 | 否 |

`ensure_references` 不下载完整的 hg38 基因组。19 号染色体参考是执行主机上已有的 mini_reference 包。`build_peakseq_mapdir` 构建 DNase2TF 需要的 PeakSeq 参考。这一行估计 1 分钟，因为区域大约是基因组的 2%；未缩放的参考构建时间是 1 小时。

步骤时间。签字总计 44 分钟（`grand_total_hours` 0.738）。环境准备 34 分钟（0.569 h）。Calling 和 motif 注释 10 分钟（0.169 h）。不含排队时间。

| 步骤 | 估计时间 |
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

Caller 的子步骤共用一次拟合墙钟时间 0.0595 h（约 4 分钟）和拟合峰值内存 4.9333 GiB。3 个 TF 的 motif 注释是 7 分钟。

总体：`[░░░░░░░░░░░░░░░░░░░░]` 0%，整项任务，Setup → Calling → Motif annotation，大约还剩 44 分钟。当前步骤：`[░░░░░░░░░░░░░░░░░░░░]` 0% Setup，大约还剩 34 分钟。

这一轮要求确认一次。这次同意会记下工作目录、创建工作区、检查集群，并一直做到提交 Slurm。

```
yes
```

环境准备先停住，因为执行主机读不到站点文件 `mcp-footprinting-agent/config/site/workstation.example.yaml`。错误是 `configuration fingerprint is empty`。重试把 `execution.config_file` 指到 `{your work directory}/config/yeti-config-20261214T021130526441Z-d35fc18e.yaml`，然后继续。

计划随后确认，`{IP}` 上的环境准备结束。分区 `{slurm partition}` 上的 Slurm 作业 `22293391` 接着跑剩下的阶段：Setup → Calling → Motif annotation。没有再启动第二次 setup。

`{your work directory}` 已确认，工作区目录已就位。主机上有 Apptainer 1.4.5。DNase2TF 和 biotools 镜像已经在那里。这次 chr19 demo 没有更多要取的托管参考，所以跳过了参考下载。PeakSeq 参考构建是 Slurm 作业 `22293383`。

总体：`[███████████████░░░░░]` 77.1%，整项任务，Setup → Calling → Motif annotation，大约还剩 28 分钟。当前步骤：`[░░░░░░░░░░░░░░░░░░░░]` 0% Calling，大约还剩 4 分钟。

Motif 注释还在后面，大约 7 分钟。不含排队时间。除非这个作业失败，驱动会一直做到报告。

```
check states
```

分区 `{slurm partition}` 上的 Slurm 作业 `22293391` 已成功结束。它不再运行。Calling 和 motif 注释都标成完成。

总体：`[████████████████████]` 100%，整项任务，Setup → Calling → Motif annotation，大约还剩 15 分钟。当前步骤：`[████████████████████]` 100% Motif annotation，Slurm 已结束。

| 阶段 | 状态 |
| --- | --- |
| Setup | 完成 |
| Calling | 完成，Slurm 已结束 |
| Motif annotation | 完成，Slurm 已结束 |

这 15 分钟是检查点仍标成 pending 的四行 setup 估计：`run_setup_environment`（3 分钟）、`prepare_run`（6 分钟）、`run_downstream`（3 分钟）、`submit_job`（3 分钟）。setup 记录本身已完成，`build_peakseq_mapdir` 也已完成。没有新作业。

## 流程如何跑完

这些步骤来自执行日志或 Slurm 记录。

1. 打开任务。`context_resolve` 创建 `task-aded766f1a5e4bd1a4100fef37f1268a`。任务上记下的目标是 bulk demo、不依赖 motif，主机 `{IP}`，分区 `{slurm partition}`，工作目录 `{your work directory}`。
2. 还没有 caller 时做计划。`plan_request(scenario=bulk)` 读取已发表的 bulk 配置。下一步点名的工具是 `recommend_caller`。
3. 给不依赖 motif 的 caller 排序。`recommend_caller` 使用实验类型 ATAC-seq、目标 balanced、CPU、`gpu_available` false、细胞系 GM12878、`n_reads` 2408718、`n_tfs` 3。`suggested_caller` 是 DNase2TF。
4. 带上这个 caller 再做计划，仍未确认。第二次 `plan_request` 把 caller 设为 DNase2TF，strategy 设为 `motif-agnostic`。
5. 登记主机。`use_execution_host` 设置 mode ssh、executor `hpc`、scheduler slurm、分区 `{slurm partition}`，以及上面的工作目录。
6. 确认。第三次 `plan_request` 使用 `confirm=True`。`frozen_plan_revision` 是 1。顺序是 Setup → Calling → Motif annotation。
7. 工作目录。`plan_workdir` 使用 `confirm_workdir=True` 和 `confirm_create_dirs=True`，记下 `{your work directory}`。`directory_exists` 为 true。`workspace_init.created` 为 true。
8. 环境清单。`plan_setup_environment` 在执行主机上探测到 Apptainer 1.4.5。
9. 失败的那次 setup。日志第 9 次调用，`run_setup_environment`，状态 failed，用时 3.2239 秒。没有打开科学尝试。
10. 完成的那次 setup。第 14 次调用，`run_setup_environment`，状态 ok，用时 95.7481 秒。这次编排里 `sync_drivers` 和第二次 `check_run_readiness` 成功，`ensure_references` 被跳过，`build_peakseq_mapdir` 提交了 `22293383`。返回的下一步是 Slurm `22293391`。
11. Calling。`{your work directory}/runs/DNase2TF/slurm.22293392.out` 以 `[dnase2tf-merge] FDR=0.01 dnase2tf_footprints_fdr0.010000.bed -> .../footprints.bed (57289 rows)` 结束。sacct 用时 1 分 34 秒。`_setup/execution_record.json` 记下 caller 阶段完成，估计 0.0595 h，`serial_sum` 实际 0.033585 h，`slurm_state` 为 `COMPLETED`。sacct 用时和 0.033585 h 是两种测量。两者都按记录保留。
12. Motif 注释。`motif/slurm.22293419.out` 记下 3 个 TF、来自 `footprints.bed` 的 57,289 行 MAIN_CHR、写入 `motif/footprints_scored.bed` 的 20,565 个 footprint，以及其中 1,532 个已注释。sacct 用时 3 秒。
13. 磁盘上的报告。`runs/DNase2TF/RUN_REPORT.md`、`summary.html` 和 `notebook/report.ipynb`（15 个 cell）。报告的单元表仍写着状态 `staged`、作业未记录，以及 “No figures to show.”。BED、`footprints.summary.json` 和 Slurm 作业是执行证据。

`runs/DNase2TF` 和 `runs/DNase2TF/motif` 里还留着更早的 Slurm 日志。作业 `22293392` 和 `22293419` 属于这次任务。

## 结果

`footprints.summary.json` 记下 caller `dnase2tf`、57,289 个 footprint、0 行格式错误、宽度中位数 15 bp（均值 16.45，范围 6–30，p90 29）、总宽度 942,643 bp、一条染色体。`footprints.bed` 里每个区间都在 chr19。分数是 BED 第 5 列的 `abs(DNase2TF p/score)`。分数越高，call 越强。QC 状态是 `ok`。

这些字段从 BED 数出来，再写到 BED 旁边：

```python
report["n_footprints"] = len(rows)
report["malformed_rows_dropped"] = malformed
if rows:
    widths = sorted(r[2] - r[1] for r in rows)
    report["median_width"] = widths[len(widths) // 2]
    report["total_bp"] = sum(widths)
    report["chromosomes"] = len({r[0] for r in rows})
sem = SCORE_SEMANTICS.get(caller)
if sem:
    report["score"] = sem
(outdir / "footprints.summary.json").write_text(json.dumps(report, indent=2))
```

57,289 个分数里有 44 个非有限值。有限分数的最大值是 31.486019。非有限值排在最后时，分数列的中位数是 4.370615，第一四分位数是 3.775097，第三四分位数是 5.4066。

| 文件 | 含义 |
| --- | --- |
| `footprints.bed` | FDR 0.01 合并后的 call，57,289 行 |
| `footprints.summary.json` | 计数、宽度、分数含义、QC 状态 |
| `dnase2tf_footprints_fdr0.010000.bed` | 合并行里点名的、写出 `footprints.bed` 的 caller BED |
| `peaks_for_dnase2tf.bed` | 送进 caller 的 5,845 行 |
| `motif/footprints_scored.bed` | 为 motif 注释写出的 20,565 个区间 |
| `motif/footprints_3.bed` | 20,565 个区间，三列，没有分数 |
| `motif/footprint_tf_annotations.tsv` | 20,565 行区间加表头。列 `annotated_tfs` |
| `motif/motif_summary.json` | 3 个 TF 为 ok，1,532 个 footprint 带有 TF 名称 |
| `motif/tf_list.effective.txt` | CTCF、CEBPB、BCL11A |
| `motif/tf_overlap_counts.tsv` | 每个 TF 的重叠计数 |
| `RUN_REPORT.md` | 报告正文。任务、运行、用时和单元作业被写成未记录 |
| `notebook/report.ipynb` | 从执行记录组装的 15 个 cell |

`motif/tf_overlap_counts.tsv`：

| TF | 状态 | 已注释 footprint | 重叠行 |
| --- | --- | --- | --- |
| BCL11A | ok | 179 | 179 |
| CEBPB | ok | 11 | 22 |
| CTCF | ok | 1,358 | 1,448 |

`annotated_tfs` 列有 1,342 行只有 CTCF，163 行只有 BCL11A，11 行只有 CEBPB，16 行同时有 BCL11A 和 CTCF。这四项合计 1,532，与 `n_footprints_with_tf` 相同。其余 19,033 行注释为空。`motif_summary.json` 记下 `n_tfs_error` 为 0。

## 图

`RUN_REPORT.md` 写着 “No figures to show” 和 “No output files were recorded.”。`summary.html` 是 5,062 字节，与 `RUN_REPORT.html` 相同，`notebook/report.ipynb` 重复执行记录。下面四张图由这次运行的 `footprints.bed` 和 `motif/tf_overlap_counts.tsv` 画出。

### 长度

![Footprint length distribution](demo_assets/bulk/footprint_length.png)

每个 call 的区间宽度。填充曲线是逐碱基计数经过 1 bp 高斯平滑后的结果，黑线是中位数 15 bp。这份 BED 里的宽度都在 6 到 30 bp 之间。

### 分数

![Footprint score distribution](demo_assets/bulk/footprint_score.png)

BED 第 5 列是 `abs(DNase2TF p/score)`。分数越高，call 越强。44 个非有限分数没有画进图里。横轴止于 16。有 9 个有限分数高于 16，其中最大是 31.486019。

### 染色体

![Footprints by chromosome](demo_assets/bulk/chromosome_counts.png)

57,289 个区间都在 chr19 上。

### 注释到的 motif

![Annotated footprints by TF](demo_assets/bulk/motif_annotated.png)

带有 TF 名称的 footprint：CTCF 1,358，BCL11A 179，CEBPB 11。CEBPB 的这 11 个 footprint 对应 22 行重叠。

`workflow_health` 读到的检查点，在 Slurm 作业已经 `COMPLETED` 之后，仍把 `run_setup_environment`、`prepare_run`、`run_downstream` 和 `submit_job` 列为 pending。它们的估计加起来就是那条进度条上的 15 分钟。Setup、Calling 和 Motif annotation 的阶段条是 100%。
