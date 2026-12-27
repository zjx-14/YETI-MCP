# Questionnaire — canonical `Q1`–`Q21`

**MCP Footprint Agent only** (`mcp-footprinting-agent`, `python -m mcp_footprint`). The
legacy HPC sample-TOML benchmark runner is a **separate** product — it does not use this
question numbering or MCP tools such as `plan_request` / `prepare_run`.

There is **no server-side Q-table draft store**. User paths and parameters belong on
**`plan_request`** (`user_inputs`). Missing values are asked in the conversation and
recorded in the agent **Q table** (Table A / Table B in [`../AGENTS.md`](../AGENTS.md)).
Do not restore a retired ledger snapshot from these option lists.

**Single source of truth** for this MCP server's questionnaire and option sets — the
canonical slots `Q1`–`Q20`, the appended `Q21` phenotype-table slot, plus the
operational approvals — and the home of the
`recommend_caller` scoring formula. Gates live in
[`../AGENTS.md`](../AGENTS.md) and [`confirmation_defaults.md`](confirmation_defaults.md).

`AGENTS.md` and `confirmation_defaults.md` only **point** here for the option tables — do
not restate them. The `Q` numbers are **stable** and must never be renumbered; new
questions are **appended**. The per-session extras (`E1`, `E2`, …) and the two-table
reporting format are defined once in [`../AGENTS.md`](../AGENTS.md) → "Question ledger".

When asking a fixed-choice slot, call `prompt_fixed_choice` and show the question plus every option's label, explanation, and judgment. Do not
pre-select. Slots: `Q1` / `analysis_goal`, `Q2` / `assay`, `Q9` / `recommendation_preference`, `motif_strategy` / `method_type`.
The same tool covers `Q3`, `Q5b`, `Q7`, and `Q10`.

Questions stay on until the user explicitly waives them on that call (`waived_gates`).
The server does not write or read `config/confirmation_policy.json`. Passing a
`confirm_*` flag from memory of an earlier run is not consent.

---

## Canonical slots

### `Q1` — Analysis goal (single choice)

Ask with `prompt_fixed_choice(slot='Q1')`. Show each option's explanation and judgment.

| Option | `goal` value | Profile hint |
|--------|--------------|--------------|
| A. 只要 footprint BED | `footprint_only` | main / scbenchmark |
| B. Footprint + motif 注释 | `footprint_motif` | main / scbenchmark |
| C. 还要 evaluate（AUPRC vs ChIP） | `footprint_evaluate` | **main only** |
| D. GWAS：LDSC（cell-type h²） | `gwas_ldsc` | **scbenchmark** |
| E. GWAS：g-chromVAR | `gwas_gchromvar` | **scbenchmark** |
| F. GWAS：LDSC + g-chromVAR | `gwas_full` | **scbenchmark** |

**Routing checks (agent internal):**

- `goal` ∈ {`gwas_*`} → force `profile: scbenchmark`; require scATAC with **cell-type**
  labels (`h5ad` or `barcode_map`) or a prepared per-CT bulk; **confirm the cell-type
  list** (all vs subset) — see `Q5c`.
- `goal == footprint_evaluate` → force `profile: main`; ask for cell line
  (K562 / GM12878 / other).
- `assay == scATAC` + main goals → prep must include `scatac_pseudobulk`; typical mode is
  **library** (barcode whitelist → one bulk), not per-CT unless the user wants CTs.
- `assay == deaminase` + Footprint-tools → Footprint-tools can run on the expanded
  pseudo-cutsite BAM. Keep the depth caveat for `learn_dm`. Do not drop the caller
  for deaminase.

### `Q2` — Assay (single choice)

Ask with `prompt_fixed_choice(slot='Q2')`. Show each option's explanation and judgment. Do not infer the assay from a path.

| Option | `assay` | `library_mode` | Notes |
|--------|---------|----------------|-------|
| DNase-seq bulk | `DNase` | `bulk` | BAM + peaks |
| ATAC-seq bulk | `ATAC` | `bulk` | BAM + peaks |
| scATAC-seq | `scATAC` | `single_cell` | fragments + (h5ad **或** barcodes **或** barcode_map)；缺注释时必须问 `Q5b` |
| deaminase-based assay | `deaminase` | `bulk` | One assay. The usual input is a deaminased BAM. Every caller except ACCESS-ATAC runs pseudo-cutsite on that BAM before calling. ACCESS-ATAC reads the deaminased BAM directly. After `deaminase_pseudocutsite`, `prepare_run` keeps the token `pseudo-cutsite` so the shift is not applied again. ACCESS-ATAC also runs on DNase-seq and ATAC-seq. |

### `Q3` — Motif metric preference

Ask with `prompt_fixed_choice("Q3")` and show each option's explanation and judgment.
Asked when `goal` includes evaluate, or when the user cares about accuracy. This is the
motif-annotation scope, **not** the evaluate metric axis (that is `Q10b`).

| Option | `motif_mode` |
|--------|--------------|
| Per-TF annotated motifs | `annotated` |
| Motif-agnostic global | `motif_agnostic` (alias: `denovo`) |
| Both | `both` |

### `Q4` — Data source

| Option | `data_source` |
|--------|---------------|
| 我有本地 BAM/peaks/fragments | `user_paths` |
| 帮我在 ENCODE 找 | `encode_search` |
| 帮我在 SRA 找 | `sra_search` |
| 先用仓库 benchmark 示例试跑 | `benchmark_template` |

### `Q5` — Paths (for `user_paths`)

Pass paths on `plan_request` (`bam`, `peaks`, `fragments`, …) and record them in
Table A row `Q5`:

| Assay | Required | Optional |
|-------|----------|----------|
| DNase / ATAC | `bam`, `peaks` | `fimo_root`, `chip_bed` |
| scATAC | `fragments` | `peaks`, `barcodes`, `h5ad` + obs columns, `barcode_map`, `pseudo_bulk_paired_end` |
| deaminase | deaminased `bam` (or a FASTQ pair, which is aligned first) | The plan inserts pseudo-cutsite for every caller except ACCESS-ATAC. A read count estimates time before that step runs. |

Propose `sample_name` (e.g. `user_<cellline>_<assay>`); must match `^[A-Za-z0-9_]+$`.

### `Q5b` — scATAC barcode / annotation

Ask with `prompt_fixed_choice("Q5b")` and show each option's explanation and judgment.
Required whenever `assay == scATAC` and prep includes `scatac_pseudobulk`. Pipeline
modes: **library** (whitelist → one bulk), **by_celltype** (h5ad / barcode→CT map),
**merge_all** (every fragment barcode). Missing barcodes is **not** an implicit
merge_all — **stop and ask**:

> 没有 barcode 白名单或细胞类型注释时，pseudo-bulk 会把 fragments 里**所有** barcode
> 并成一个 BAM（可能含低质量细胞）。请选择：

| Option | `scatac.aggregation_mode` | Needs |
|--------|---------------------------|-------|
| A. 提供 `barcodes.tsv(.gz)`（Cell Ranger / GEO 白名单） | `library` | `paths.barcodes` or `scatac.barcodes` |
| B. 按细胞类型：`h5ad` 或 `barcode\tcell_type` 表 | `by_celltype` | h5ad + obs 列，或 `barcode_map` |
| C. 确认合并 **全部** fragment barcode | `merge_all` | `merge_all_confirmed_by_user: true`（仅同源细胞系、无 CT 标签时） |
| D. 在 fragments 同目录自动找 `barcodes.tsv(.gz)` | `library` | 找到后给用户看路径再确认；找不到则回到 A–C |

If barcodes exist beside fragments, **still confirm** before using them (auto-discovery
is a hint, not consent). MCP gate: `confirm_merge_all=True`; `bam_layout` default
**paired** (`pseudo_bulk.paired.bam`, bedpetobam) with `confirm_bam_layout=True`.

### `Q5c` — Cell types (after `Q5b`)

| `aggregation_mode` | Ask |
|--------------------|-----|
| `by_celltype` | 要哪些细胞类型？全部（过 `min_cells`，默认 50）还是子集？记下 `scatac.cell_types`（`all` 或 slug 列表）并设 `cell_types_confirmed_by_user: true`。GWAS 目标 **必须** 走此模式。 |
| `library` / `merge_all` | 确认做成 **整库一个** pseudo-bulk（无 CT 拆分）。GWAS / scbenchmark 血统分析 **不够**；应改选 B。 |

Do **not** invent cell-type names. If h5ad is available, list observed types (or say you
will list them after a read-only obs probe) and let the user pick. MCP gate:
`cell_types=` or `confirm_cell_types=True`.

### `Q6` — Depth

> 数据量大概多少？（reads / cells / 或「不清楚」）

Set `depth.unit`, `depth.estimated`, and rough `depth.pct_of_benchmark_100` vs
K562/GM12878 100% slices. If `< 10%` of benchmark → warn `no_footprint` risk; note in
`qc.warnings`. MCP reads library size from the BAM index / fragments file — do not ask
the user for a read count there.

### `Q7` — Runtime (single choice)

Ask with `prompt_fixed_choice("Q7")` and show each option's explanation and judgment.

| Option | `runtime` |
|--------|-----------|
| 本地调试（smoke test） | `local_debug` |
| Slurm 集群 | `slurm` |

### `Q8` — Resources

Record in Table A and pass on **`recommend_caller`** when the user stated them
(the MCP tool does **not** read a stored ledger). They are hard feasibility limits,
not a scientific score.

- `resources.cpus` (default 16; planning text)
- `gpu_available` (yes/no). `no` marks a GPU caller infeasible for this run. ChromBPNet and scPrinter stay in the motif-agnostic eight. A missing GPU does not delete them from the percentile, and it is not treated as missing benchmark data.
- `max_wall_hours` (e.g. 12, 24, 48). A recorded runtime above the cap marks that caller infeasible for this run. A missing runtime is the worst time score. It does not drop the caller.
- `max_mem_gb`. A recorded peak memory above the cap marks that caller infeasible for this run. A missing peak memory is the worst memory score. It does not drop the caller.
- `resources.apptainer_ok` (cluster SIF available?)

### `Q9` — Priority (single choice)

Ask with `prompt_fixed_choice(slot='Q9')`. Show each option's explanation and judgment. No option is the default.

| Option | `goal` on `recommend_caller` | Ordering |
|--------|------------------------------|----------|
| 速度优先 | `speed` | Time 0.80; the other 0.20 splits Accuracy:Robustness:memory 6:2:1. |
| 只看速度 | `speed_only` | Time 1. Accuracy, robustness, and memory are 0. |
| 准确性优先 | `accuracy` | Accuracy 0.80; the other 0.20 splits Robustness:time:memory 2:1:1. |
| 只看准确性 | `accuracy_only` | Accuracy 1. Robustness, time, and memory are 0. |
| 平衡 | `balanced` | **Preference score** (0.60 accuracy, 0.20 robustness, 0.10 time, 0.10 memory). The six Accuracy metrics and two Robustness metrics each count as 0.10, as do time and memory. Integrated Score on the row is **not** a term. There is no `balanced_only`. |
| 降采样稳健性优先 | `robustness` | Robustness 0.80; the other 0.20 splits Accuracy:time:memory 6:1:1. |
| 只看降采样稳健性 | `robustness_only` | Robustness 1. Accuracy, time, and memory are 0. |
| 内存优先 | `memory` | Memory 0.80; the other 0.20 splits Accuracy:Robustness:time 6:2:1. |
| 只看内存 | `memory_only` | Memory 1. Accuracy, robustness, and time are 0. |

A stated “优先” stays the shared-weight row. Pass `*_only` only when the user wants that axis alone. Both use the same preference score.

Pass the chosen value as `goal=`. An omitted goal asks the user; Integrated Score is not assumed. Per-TF footprint AUPRC
is one of the six Accuracy metrics, not a separate goal. `objectives` and `priorities` are preference weights unless the user asks for a non-weighted comparison: `comparison=pareto`, `tradeoffs_ok=true`, or `comparison=lexicographic`.

**Table A row `Q9`** also shows the **confirmed footprint caller** after
`recommend_caller` and user approval. For `call_with_registry`, the run plan blocks
until `caller` is set on `plan_request`. `evaluate_external_only` shows `caller=n/a`.

### `Q9b` — Genomic range

Before any MCP `prepare_run` / long Slurm submit:

| Option | Meaning |
|--------|---------|
| 全基因组 | `confirm_genome_scope=True` |
| 冒烟 / 部分染色体 | `chroms='chr20'` 或逗号列表（所有方法经 prep 子集 BAM+peaks） |
| BinDNase/MILLIPEDE 训练·验证 | **仅监督**：BinDNase 始终；MILLIPEDE 仅 `mode=supervised`（unsupervised 不在 Q 表选项中提供）。默认 train=chr1–16 / test=chr17–22,X，用本样本自己的 ChIP-seq |
| BinDNase 跨细胞（可选，非默认） | `genome_mode='cross_cell'` 且 `train_cell='K562'` 或 `'GM12878'`。用该细胞系已提供的 ChIP-seq 训练，再预测当前 BAM。训练和预测都是 chr1–22,X，不做染色体留出 |

Prefer MCP `plan_genome_scope` to show choices; never assume full genome silently.
Defaults and full tables: [`confirmation_defaults.md`](confirmation_defaults.md) §Genomic
range.

### `Q10` — Include evaluate? (single choice)

Ask with `prompt_fixed_choice("Q10")` and show each option's explanation and judgment.

**Default: `evaluate.enabled: false`** — plan stops at `footprint_motif` (no AUPRC). Even
if the user picked **C** in `Q1` (not explicit `footprint_evaluate`), **still ask**:

> Evaluate 会用 TF ChIP ground truth 计算 AUPRC（motif / motif-agnostic）。**默认不做**，
> 只做 footprint + motif。是否要加 evaluate？若加，我会根据 benchmark 给出预期耗时。

| Option | `evaluate.enabled` | Notes |
|--------|-------------------|-------|
| A. 不需要（默认） | `false` | `chip_source: none`; skip evaluate |
| B. 需要 evaluate | `true` (pending chip) | Continue to **Q10b** then `Q11`; show ETA before final confirm |

If `Q1 == C`, pre-select B but **still** run `Q10b`, `Q11` and ETA — do not skip
confirmation.

**Expected time.** Before the user confirms which steps to run, show
`plan_request` → `plan.step_estimates.text` **and** `estimate_table.markdown_table`.
Show the **table** so the user sees one authoritative number. Rows:

| 用途 | 何时用 |
| --- | --- |
| **用户确认 / 签字** | `grand_total_hours` — 计算+环境，confirm 前以此为准 |
| **其中·环境配置** | `setup_hours` — 规划合计（体积/默认速率） |
| **其中·Calling 与下游** | `total_hours` — 历史 run 缩放 |
| **环境（含探测，参考）** | `plan_setup_environment` / `setup_eta` — 登录节点短测，可长于规划 |
| **运行中剩余** | `workflow_health` — checkpoint 动态，不替代签字合计 |

Each step estimate in `step_estimates.text` is from previous runs of the chosen method,
scaled to the library, scheduler, and container runtime. Caller, motif, evaluate,
mpbs_peak, LDSC, g-chromVAR, and finemapping scale from the historical reference
table by assay, cell line, depth, and group count.
During setup or a run, call **`workflow_health`**
(`job_id` / `prep_run_dir` when relevant) and write the bars in the user's
language. `bars.text` is the English log. Keep one Overall progress bar weighted
by `plan_request` `step_estimates`, the current step and its macro phase,
and the remaining time for each phase, including the inner setup tools.
`setup_health` / `job_health` / `preprocess_health` stay segment-only diagnostics.

### `Q10b` — Which evaluate metric? (only if `Q10 = B`; mandatory)

> Evaluate 和 peak MPBS 是**两种不同**的 AUPRC（排序对象、分数来源、产物路径都不同）。
> 两者都在 `mltools` 容器里跑，和 footprint evaluate 同一条 Apptainer 路径。

| Option | `evaluate.metrics_axis` | MCP action | Primary artifact |
|--------|-------------------------|--------------|------------------|
| A. 仅 footprint AUPRC（主 benchmark） | `footprint_auprc` | `run_downstream(evaluate)` | `{run_dir}/evaluate/metrics.json` |
| B. 仅 peak MPBS（次级；peaks 内 FIMO + native track） | `mpbs_peak` | `run_downstream(mpbs_peak)`（`mltools`） | `{run_dir}/evaluate/mpbs_peak/metrics.json` |
| C. 两者都要 | `both` | `run_downstream(evaluate)` 与 `run_downstream(mpbs_peak)` | both trees under `evaluate/` |

MCP tools: `prompt_evaluate_metric_choice(runtime=slurm|mcp)` (sets
`confirm_metrics_axis=True`), `resolve_evaluate_metrics(metrics_axis)`,
`explain_evaluate_vs_mpbs()`, `plan_mpbs_backend(caller)`, `run_downstream(stage="mpbs_peak")`. Full
detail: [`confirmation_defaults.md`](confirmation_defaults.md) §Evaluate vs peak MPBS.

### `Q11` — ChIP source (only if `Q10 = B`)

| Option | `evaluate.chip_source` | Action |
|--------|------------------------|--------|
| 1. Benchmark 默认 ChIP | `benchmark_default` | Map `cell_line` → `chip_bed_k562` / `chip_bed_gm12878` |
| 2. 我有 ChIP BED 路径 | `user_path` | Set `paths.chip_bed` or `evaluate.chip_bed`; verify file in QC |
| 3. 帮我从 ENCODE 找 | `encode_search` | Search ENCODE for TF ChIP narrowPeak matching `cell_line`; download path → `evaluate.chip_bed` before recommend |
| 4. 取消 evaluate | — | Set `evaluate.enabled: false` |

Benchmark GT unions (K562 / GM12878) are staged from Zenodo 23060054 — see
[`dependency_inventory.md`](dependency_inventory.md) → `chip_bed.K562`. A user
`chip_bed=` skips the download. If `cell_line` is **other** and the user wants evaluate
→ require `user_path` or `encode_search`; do not use K562/GM12878 defaults.

### `Q12` — GWAS annotation flank (`extend_bp`; only if `goal` ∈ {`gwas_ldsc`, `gwas_gchromvar`, `gwas_full`})

Before `run_ldsc` / `run_gwas` / pipeline `gwas_ldsc` / `gwas_gchromvar`, confirm how footprint
intervals are padded for LDSC export and g-chromVAR staging.

| Choice | `extend_bp` | When to use |
|--------|-------------|-------------|
| **A. fps0（默认）** | `0` | Caller core interval only — **catalog default** (pipeline `[tools.gwas_ldsc]` / `[tools.gwas_gchromvar]`, MCP `benchmark_gwas.extend_bp`) |
| B. fps50（历史对照） | `50` | Match published benchmark heatmaps (`*.fps50.hg38` stems) or ±50 bp flank sensitivity |

**Agent:** Propose **A** unless the user asks for legacy fps50 or a flank comparison. Record the
choice in the site YAML (`gwas.extend_bp`) and pass MCP `extra={"gwas_extend_bp": "0"|"50"}` on
LDSC jobs when overriding config. g-chromVAR uses the same `extend_bp` in the benchmark pipeline;
MCP `run_gchromvar` reads per-cell-type BEDs as staged (fps0 = no extra padding in the driver).

If `goal` is not GWAS-related, answer **`n/a — not GWAS`**.

---

## Continued slots — the remaining `plan_*` / `prompt_*` gates

`Q1`–`Q12` cover the interview. The gates below are the other points where the agent
refuses to proceed until the user answers (`confirm_*=True` in this turn). They were
previously documented only in
[`confirmation_defaults.md`](confirmation_defaults.md); they are canonical slots here so
the two-table ledger can show them. Append-only — never renumber.

### `Q13` — Input mode & provenance

MCP `prompt_input_mode` → `call_with_registry` (run a caller) vs
`evaluate_external_only` (score a user footprint BED/track, **no** `prepare_run`).
Then `prompt_data_provenance` for where the data came from.

| Choice | MCP tools | Do not use |
|--------|-----------|------------|
| `call_with_registry` | `prompt_data_provenance` → `check_run_readiness` → `prepare_run` | — |
| `evaluate_external_only` | `prompt_input_mode` → `assess_external_footprint` → `prompt_evaluate_metric_choice` (`Q10b`) → `check_external_evaluate_readiness` → `plan_external_evaluate` → `run_downstream` | `prepare_run` / caller `submit_job` |

External footprint BED is an absolute path on the execution host; an optional
wig/bigWig beside it enables peak MPBS. Per-TF footprint AUPRC needs `motif` / `motif_import`
(or pre-built `annotations`). Related gate: `confirm_external_evaluate` on
`plan_external_evaluate`.

### `Q14` — Cut-site shift (`pre_shifted`)

MCP `plan_cut_shift` → `confirm_shift`. Ask before `prepare_run` because a wrong pick
offsets **every** footprint.

| Assay | Proposed `pre_shifted` | Note |
|-------|------------------------|------|
| DNase, or a pseudocutsite-adapted BAM | no gate (`0`) | the adapted BAM already sits on the signal |
| ATAC / deaminase | `0` (raw) | drivers apply +4/−5 themselves |
| scATAC | `4/-5` | Cell Ranger **fragments** convention |

The proposal is a soft default, **not** a verdict: match it to the actual input. A
Cell Ranger *fragments* file is already corrected (`4/-5`); a read-level BEDPE/BAM
(`bamtobed -bedpe`, mates at read length) is raw (`0`). When both are plausible, settle
it empirically (see the GSE244618 A/B in
[`gse244618_brain_snatac_footprint_session.md`](gse244618_brain_snatac_footprint_session.md) §8.1).

### `Q15` — TF / motif scope

MCP `plan_tf_scope` → `confirm_tf_scope`. `prompt_fixed_choice(slot='motif_strategy')` chooses a method
category, motif-agnostic or motif-informed, not a motif family. Show that prompt's
explanation and judgment for each category.
Default for a cell line with a curated list is `scope_mode='cell_chip'` +
`cell_line='K562'|'GM12878'` (ChIP∩FIMO lists under `data/tf_lists/`), **not** the
legacy TRACE full list. A full-library scope requires an explicit `confirm_tf_scope=True`;
a smoke run may use `max_motifs=N`. The resolved list feeds motif, evaluate, and
`mpbs_peak` (MA-filtered FIMO subdirs).

### `Q16` — Peaks source

Ask **before** `prepare_run` / pseudo-bulk submit whenever the user gave BAM/FASTQ/
fragments but no peaks. MCP `plan_peaks_source` → `confirm_peaks_source`;
`plan_peak_calling` + `run_peak_calling` execute MACS2 (`confirm_peak_calling=True`).

| Situation | Default proposal | Gate |
|-----------|------------------|------|
| BAM/FASTQ/fragments, no peaks | **MACS2** on the alignment | `peaks_source=` + `confirm_peaks_source=True` |
| User has peaks BED/narrowPeak | supply | `peaks=/path` (+ confirm for deaminase/ACCESS-ATAC, and for scATAC when the path is a bulk ENCODE ATAC file) |
| scATAC pseudo-bulk | MACS2 on `pseudo_bulk.paired.bam` | `peaks_source=macs2`; `ENCFF346CZA` / `ENCFF855PCP` are bulk ATAC peaks and do **not** auto-confirm |
| Deaminase / ACCESS-ATAC, no peaks | `peaks_source=internal` (ACCESS driver MACS2; omit `peaks=`) | ask first |

### `Q17` — BAM layout

MCP shows `bam_layout_plan` (default **paired**) before pseudo-bulk or pseudo-cutsite
prep; submit only with `confirm_bam_layout=True`. Paired is required for
`pseudo_bulk.paired.bam` (bedpetobam) and matches RGT-HINT `--paired-end` / MACS2 BAMPE.

### `Q18` — ACCESS-ATAC k-mer bias

MCP `plan_access_bias` → `confirm_bias_strategy`. Default `bias_source=skip` — there is
**no** uniform k-mer fallback. `bias_source=naked` plus `naked_bam=` only when the user
supplies an enzyme-matched naked-DNA control.

### `Q19` — Method settings

MCP `plan_method_config(caller)` → `confirm_method_config`. **Show** the table of
algorithm defaults, but **do not interview** the user key-by-key — accept defaults or
take `method_config={changed keys only}`. Confirmed values are written to
`{run}/method_config.env` and sourced by the driver. Ask again next run unless
`method_config` was waived.

### 执行目标（运行参数 — 在 `Q20` 之前）

**对用户（白话）：** 只要说在哪跑即可，例如：

- 「本机跑」
- 「连某一台集群，目录用绝对路径，分区用集群上的分区名」
- 「检查一下集群」（仅探测，不提交作业）

**对 Agent：** 只调 **`use_execution_host(where=…, work_dir=…, partition=…)`**。
不要把 `register_runtime_executor`、`capabilities`、`FOOTPRINT_MCP_MODE` 等参数展示给用户。
工具返回的 `summary` 是英文日志。用其中的事实，按用户正在使用的语言复述，不要原样贴出。

| User says | Agent calls (not shown to user) |
|-----------|----------------------------------|
| 本机 / 这台电脑 | `use_execution_host(where="local")` |
| 某集群 + 可选目录/分区 | `use_execution_host(where="<Host/IP>", work_dir="…", partition="…")`。同一对话里后面的调用沿用本进程已经记下的目录和分区。别的对话不继承。不要从 `execution_session.local.json` 读取，也不要写进执行器登记 |
| MCP 刚重载、registry 还在 | `connect_runtime_host(apply_only=True)` |
| 仅探测 / 恢复绑定 | `connect_runtime_host()` |

Low-level tools (`register_runtime_executor`) stay for debugging; list executors with `use_execution_host(list_only=True)`.

`target` must be a name OpenSSH understands (`~/.ssh/config` alias or hostname). Do not
embed keys in the registry file. Record the chosen `executor_id` in **Table B** as the
first execution row (for example `E_exec: 执行主机 → hpc → <ssh-host>`).

After a successful registration, show `loaded_execution` to the user (`mode`,
`scheduler`, `partition`, `container_runtime`, `runs_root`). **Do not reload MCP**
to apply the host — reload only returns the Clean local launcher. If the process
still shows local after register, call `connect_runtime_host(apply_only=True)` or
`connect_runtime_host(apply_session=True)`. Optional: merge
`.cursor/mcp.hpc.example.json` into `.cursor/mcp.local.json` so **new** MCP starts
in ssh mode without a second apply call.

### `Q20` — Workdir & directory creation

Before any run: `plan_workdir()` shows `runs_root` and the derived cache/data/driver
paths (no mkdir); user OKs the paths → `confirm_workdir=True` (still no mkdir); user OKs
creation → `confirm_create_dirs=True` on `plan_workdir` / `prepare_run` /
`pull_container_images` / `fetch_benchmark_data` / `run_setup_environment`. Override at
deploy with `FOOTPRINT_MCP_RUNS_ROOT` (re-read on server restart; the user must
re-confirm). `inspect_inputs` and `check_images(probe=True)` refuse until workdir is
confirmed (no SSH / apptainer before the user OKs `runs_root`).

### `Q21` — Phenotype table and phenotype data

Only when `goal` ∈ {`gwas_ldsc`, `gwas_gchromvar`, `gwas_full`}. Otherwise the
ledger row is **`not asked`**. This is the place LDSC and g-chromVAR ask for the
user's own phenotypes. The built-in Vuckovic catalog is not a substitute.

Ask for two things, then confirm both in this turn:

| What | Field | Required |
|------|--------|----------|
| 表型表 | `phenotype_table` or `phenotypes` | A TSV/CSV, **or the phenotypes named in the conversation** (`"ad, bd, sleep"`, `"ad, bd, and sleep"`, or a list). Naming them is the table; a file is not required. |
| 表型数据 | optional on each named phenotype | `sumstats` (GWAS summary statistics). `pip_bed` when fine-mapping is already done. `gwas_n` is the sample size. Optional LDSC column names: `snp_col`, `a1_col`, `a2_col`, `frq_col`, `beta_col`, `p_col`. Ask for these when the user did not state them. |

Relative paths in a file resolve next to that file. MCP
`plan_phenotype_table(phenotypes="ad, bd, sleep")` lists the named phenotypes
and does **not** confirm. After the user agrees, call it again with
`confirm_phenotype_table=True`. Until phenotype confirmation is stored, a GWAS goal
stays blocked on `plan_request` / downstream gates.

| Goal | Each row must have |
|------|--------------------|
| `gwas_ldsc` / `gwas_full` | `sumstats` (LDSC reads the summary statistics) |
| `gwas_gchromvar` | `pip_bed`, or `sumstats` plus `gwas_n` (fine-mapping runs first, then g-chromVAR) |

If `goal` is not GWAS-related, answer **`n/a — not GWAS`**.

### Table B — extra annotation grouping (`E1`, `E2`, …)

Not a canonical slot. `plan_annotation_groups(ann_table=…)` reads the nucleus
annotation. Cell type remains the default group. Every other column that is
not a row key (barcode, cell id, sample id) is listed with its number of
values. The user decides whether to group by one of those columns. The program
does not drop a column for having many values and does not pick a column.

The first call lists the columns and does not confirm. After the user names a
column, `plan_annotation_groups(..., group_column=…, confirm_annotation_group=True)`
writes a derived `sample / barcode / celltype` table (the chosen label in the
cell-type slot) and a `barcode / cell_type` map. Use those with
`run_bedpe_pseudobulk` or `run_scatac_pseudobulk`. `summarize_run` on the
resulting footprint directory is the comparison. `run_ldsc` /
`run_gchromvar` on that directory is the enrichment. Decline with
`decline_annotation_group=True` to keep cell type only. If the table has no
column besides cell type and row keys, no `E` row is added.

### Operational approvals (not interview slots — no `Q` number)

These confirm a **download, staging, setup, or image pull** rather than a Q-table
choice, so they are approvals on artifacts, not questions. They still require an
explicit yes in the same turn; `gate` column is the MCP flag.

| Approval | Gate | Notes |
|----------|------|-------|
| Execution host (SSH target) | `use_execution_host` / `register_runtime_executor` → `use_execution_host(list_only=True)` if unsure | before `plan_workdir` on a new host; probe checks SSH + Slurm when configured |
| Environment setup + image pulls | `plan_setup_environment` → `confirm_setup`, `confirm_pull`, `confirm_workdir`, `confirm_download` | show `inventory` / `orchestrated_tools` first; poll `workflow_health()` (or `setup_health()` for setup-only) |
| Benchmark download verified | `verify_benchmark_download(dataset=…)` → `confirm_download_complete=True` | size vs `expected_bytes`, md5/sha256, no `.part`; a mismatch blocks prep |
| Evaluate Reference Set (Zenodo 23171650) | `plan_evaluate_ground_truth` → `stage_benchmark_reference_set(confirm_reference_set_download=True)` → `import_evaluate_reference_set_cache(confirm_import=True)` → `confirm_evaluate_gt_staging()` | user `cache_root` skips the download |
| ChIP union BEDs (Zenodo 23060054) | `plan_chip_union_staging` → `stage_benchmark_chip_unions(confirm_chip_union_download=True)` → `import_chip_union_beds(confirm_import=True)` | token `FOOTPRINT_ZENODO_TOKEN_23060054`; user `chip_bed=` skips |
| FIMO sorted cache (Zenodo 23171620, ~7.5 GiB) | `plan_fimo_cache_staging` → `stage_benchmark_fimo_cache(confirm_fimo_cache_download=True)` or `ensure_fimo(fimo_root=…, submit=True)` | token `FOOTPRINT_ZENODO_TOKEN_23171620`; user `fimo_root=` skips |
| Docker runtime probe/pull | `plan_setup_environment()` → `pull_container_images(confirm_pull=True)` | only images this path uses |
| Apptainer binary | `plan_setup_environment()` → `install_remote_apptainer(version="1.4.5")` only if `needs_install` | never install when Docker is the runtime; prefix `$HOME/.local/apptainer` |
| Local archives (no network) | `install_reference_bundle(local_archive=…)` / `stage_benchmark_*(local_archives=…)` | sidecars recorded; `confirm_download` only for archives that actually download |
| scPrinter offline cache (cold start) | `bootstrap_scprinter_offline_cache(cache=…, submit=True, ensure_image=True)` | greenfield only; `ensure_scprinter_cache(fetch=True)` is a six-file top-up. Needs Apptainer + `scprinter.sif` pre-staged. Procedure: [`scprinter_cold_start_orchestration.md`](scprinter_cold_start_orchestration.md) |

Per-stage defaults and the full gate tables stay in
[`confirmation_defaults.md`](confirmation_defaults.md) — this section only fixes the
**slot numbers** so the ledger can list them.

---

## Recommendation scoring

The agent **must not** invent rankings or reorder `recommend_caller` results.
MCP implements the order in `mcp_footprint/recommender.py`.

An omitted objective asks the user; **Integrated Score is never assumed**. Each list is
the published cohort for that assay: **8 motif-agnostic** and **7 motif-informed**.
The same names are the sets for ATAC-seq, DNase-seq, scATAC-seq, and deaminase-based assay.

| Cohort | Members |
|--------|---------|
| motif-agnostic (8) | ACCESS-ATAC, ChromBPNet, DNase2TF, Footprint-tools, RGT-HINT, Neph, Wellington, scPrinter |
| motif-informed (7) | BinDNase, CENTIPEDE, FLR, MILLIPEDE, PIQ, TOBIAS, msCentipede |

The percentile denominator is that full set. Do not rank a CPU-only subset, and
do not drop a member before scoring because it needs a GPU, because a fitted
time or memory curve is missing, or because one benchmark cell is empty. A
missing accuracy cell, robustness cell, runtime, or peak memory is worse than
every recorded value in that component. The caller stays in the 8 or the 7.

ChromBPNet and scPrinter require GPU and still have benchmark numbers. Those
numbers stay in the score. `gpu_available=no`, or a demo whose `compute` is
cpu, marks them infeasible for this run. It does not remove them. ACCESS-ATAC
can lack a fitted time or memory curve for the library being scored. That gap
is the worst time or memory score. It is not filled from another assay, and it
does not shrink the eight.

A fitted resource curve is one method, one assay, and one metric. Time and
memory are separate curves. K562 and GM12878 are pooled onto that one curve.
The x-axis is the published full-library total times the downsample fraction.
DNase-seq and ATAC-seq use read totals. scATAC-seq uses cell counts. A deaminase-based assay
uses the methods-section read totals, K562 105000000 and GM12878 250000000.
A user read count is placed on that grid, and the time estimate does not wait
for a pseudo-cutsite BAM. A cut-site count is not converted into those reads.

ChromBPNet and scPrinter are in the fitted caller sets for the assays they
support. ChromBPNet is fitted on DNase-seq, ATAC-seq, and scATAC-seq. scPrinter
is fitted on those three assays and on the deaminase-based assay. DNase2TF and MILLIPEDE are
fitted on scATAC-seq as well as on DNase-seq, ATAC-seq, and the deaminase-based assay.
ACCESS-ATAC deaminase uses the original deaminase BAM and
`deaminase_access_atac_reads`, not the pseudo-cutsite profile. A missing
fitted model uses the pooled resource table. It is not treated as an empty
time or memory cell.

The counts stay 8 and 7 unless the user asks to add a method to comparison and
recommendation. That request is `include_custom=True` on `recommend_caller`.
A registered user method stays out of the denominator until then. A caller
with no frozen row stays under `unmeasured` until the same request. The
preference lists return every member. Show that full list. `n_complete` is
the cohort that was scored, plus any method the user added.

A limit the user stated (`gpu_available=no`, `max_wall_hours`, `max_mem_gb`)
marks a caller whose **recorded** value is outside that limit as infeasible for
this run. The caller remains in the cohort. Maturity is displayed and does not
change the order.

| Request | Mechanism | Notes |
|---------|-----------|-------|
| `goal=balanced` | Preference score (`comprehensive_balanced`) | Weights 0.60 / 0.20 / 0.10 / 0.10. Six Accuracy metrics and two Robustness metrics, plus time and memory, each 0.10 |
| `goal=accuracy` | Same score | All six Accuracy metrics, including Per-TF footprint AUPRC. Primary 0.80; remainder 0.20 as Robustness:time:memory 2:1:1 |
| `goal=accuracy` / `robustness` / `speed` / `memory` | Preference score with primary 0.80 | Remaining 0.20 follows 6:2:1:1 among the other axes. Percentiles use the full cohort. A missing cell is the worst value |
| two `objectives` | Equal preference weights on the named axes | Pareto only with `comparison=pareto` |
| `priorities=[…]` | First axis 0.70, the rest share 0.30 | Lexicographic only with `comparison=lexicographic` |
| four `weight_*` summing to 1 | Same preference score | `scientific_objective` and `computational_priority` do not score |

Each component is a normalized Borda point `(n - k + 1) / n`. Rank `k` starts at 1 for the best value, and tied values share the average of the ranks they occupy. A missing value ties at the bottom. `n` is the cohort being scored.
Weights are shown on the result and are **not** renormalized when a value is
missing. That missing value is the worst percentile, and its weight stays.
Figure-2 Integrated Score stays on each row for display; it is not a default sort key.

| Request | Sort key | Direction |
|---------|----------|-----------|
| `balanced` | weighted preference score | higher |
| `accuracy` | accuracy cells / column | higher |
| `robustness` | robustness cells / column | higher |
| `speed` | runtime | lower |
| `memory` | peak memory | lower |
| two `objectives` | equal weights on the named axes | higher score |

- A missing runtime or memory value is the worst score on that component. It does not fail a hard limit and it does not leave the cohort.
- A caller with no frozen row is listed under `unmeasured` until the user asks to add it. It is not recommended, and it does not change the 8 or the 7.
- A null Integrated Score stays unranked. It is not replaced by another metric.
- Ties set `suggested_caller` to null and list `tied_callers`.
- `speed='fast'` does not change the Integrated Score order.
- An acceptable loss is `acceptable_loss` on Integrated Score, Accuracy, Per-TF footprint AUPRC, or Robustness, together with `secondary`. Callers inside that band are then ordered by the secondary column. No weight is invented. A missing objective asks. An unsupported objective, including Scalability, is reported as unsupported and is not replaced by Integrated Score.
- ATAC-seq, DNase-seq, and deaminase-based assay depths are published read totals. A deaminase-based assay uses K562 105000000 and GM12878 250000000. A fragment count is not converted into reads. A paired-end BAM index counts alignment records and is not matched to that read total. scATAC-seq matches barcode count only; per-cell depth is not on the benchmark grid. A deaminase-based assay cut-site count is not placed on the read grid.
- Extrapolated runtime or memory is shown and cannot win a speed or memory comparison or pass a hard cap. An interpolated value is checked against the higher of the two bracketing measurements.
- A counted library does not need a cell line to estimate runtime and memory. The fitted model takes an absolute count (reads or cells). Training converts each benchmark cell line's downsample percent into that count and pools the rows onto one curve per method and assay. Prediction does not take cell line as a feature. A missing cell line, an unrecognized cell line, or disagreeing cell-line sources do not block the fit.
- `exact_match` is a numerical match to the stored methods-section total. That total is approximate and was not re-counted from the frozen benchmark BAM.
- `estimate_resources_unified` (default mode `fitted`) uses the fitted wall time and peak memory, including counts outside the training range. That outside value is labeled `extrapolated` and still ranks and meets a hard limit. A metric with no fitted model falls back to the pooled resource table (every recorded sample, not one cell line). Proportional extrapolation of that table cannot pass a hard limit. Benchmark Integrated Score, Accuracy, and Robustness are not adjusted. With no counted library, runtime and memory stay on the published benchmark core values. `off` and `shadow` still read the cell-line depth curve.
- Resource rows do not record the host or CPU model. A runtime number is a
  benchmark-environment reference, not a prediction for the user's machine.

### Recommendation payload

Each ranked row has `integrated_score`, `integrated_score_rank`, `evidence` (Accuracy, Robustness,
Scalability, Per-TF footprint AUPRC, Core time, Peak memory), `reasons`, and `maturity`.
`explanation` is built from those values. There is no `score`.

```yaml
recommendation:
  ordering: preference
  suggested_caller: TOBIAS
  preference:
    preset: comprehensive_balanced
    weights: {accuracy: 0.6, robustness: 0.2, time: 0.1, memory: 0.1}
  recommendations:
    - caller: TOBIAS
      preference_score: 0.7107
      integrated_score: 14.75
      integrated_score_rank: 1
      maturity: integrated
```

If `suggested_caller` is null, show `tied_callers` or the exclusion list and ask
which column should decide. Do not pick a winner.

---

## Agent guardrails

These are not restated elsewhere:

1. **Confirm before acting** — naming a caller does not confirm the run. First
   show **What this run is** (`what_this_run_is.markdown_table`) every time, demo or not, with every row kept. Then show the unconfirmed `plan_request` (method, parameters, path, `setup_steps`,
   method settings, scope, `downloads_and_prep`, `step_schedule`, and `estimate_table`). Environment installation and configuration and preprocessing are two different major steps. The step schedule lists only steps that will run. A step that is already finished or will be skipped is not listed. In that same turn, demo or not, the plan is complete only with **Table A**
   (the Q question table: `Q1`–`Q21` every parameter row) and **Table B**
   (the E question table: every E row, or an empty table). A demo with a
   published configuration fills those rows and does not omit either table.
   Then stop. The user decides whether to confirm execution or to change the
   plan. A requested change is not confirmation: show the complete plan again,
   including both tables. Before that plan is shown, the only run confirmation
   is permission to download missing demo inputs (`prepare_demo` or
   `install_demo_package` with `confirm_download=True`). Do not ask the user
   to confirm any other workflow run. No `fetch_*` / `stage_*`, and no
   `prepare_demo` without that download flag, until `plan_request(confirm=True)`.
   No `prepare_run` / `submit_job` until the user
   has confirmed that complete plan. That one agreement covers creating
   directories, pulling images, installing the environment, downloading
   reference data and any other download, and submitting the job. Pass the
   relevant `confirm_*` flags from that agreement. Do not ask those separately,
   and do not ask again.
2. **Login / jump node — no compute** — never run heavy analysis on the login node.
   Submit compute via Slurm (`slurm_submit`). Login node is OK only for git sync,
   `plan` / `ensure --no-run`, job submit/status, and light metadata probes.
3. **One status check per user request** — report RUNNING/PENDING and stop. No cross-turn
   polling loops.
4. **No mass cancel** — never `scancel -u` / `-a` / `--user`, or piping `squeue` into
   `scancel`. Cancel only explicit numeric job IDs the user names, or `squeue` filtered by
   a job name the user approves.
5. **QC on the earliest source BAM only** — alignment / path QC runs on the earliest
   source BAM (or fragments / h5ad), **before** footprint calling. Never treat a
   post-footprint BED or a downstream intermediate as the QC target.
6. **No directory exploration by default** — do not browse large trees to "see what's
   there"; use known paths, the local layout, or ask.
7. **g-chromVAR requires a finemapping PIP BED** — before any `gwas_gchromvar` /
   `gwas_full` run, check the PIP BED exists. If it is missing, **warn the user** and
   offer LDSC-only, or a finemapping prep step first; do not silently drop
   g-chromVAR. (LDSC does not need it.)
8. **Table B — site-agnostic** — the repo ships without team filesystem paths. Missing
   GM12878 (or K562) fixture data → `list_benchmark_datasets` → `fetch_benchmark_data`
   into `runs_root`, or the user changes `data_source` / paths. `E1`, `E2`, … are
   numbered **for this session only** (not the same as example docs).
9. **``** — **retired**; ignored on `prepare_run` / `submit_job`.
   Use confirmed `plan_request` and explicit `confirm_*` flags instead.

---

## Presentation templates

### Question-table summary (before `prepare_run` / `submit_job`)

After the method is chosen, show the complete unconfirmed plan before the user
decides. Show **What this run is** every time, demo or not. Then show the
unconfirmed plan, its time reference, **Table A** (the Q question table), and
**Table B** (the E question table) in that same turn (see [`../AGENTS.md`](../AGENTS.md)
→ "Question ledger"). Then stop. The user confirms execution or requests a
change. The YAML below is the shape of that plan:

> 以上是完整计划，含 Q 问题表与 E 问题表。请确认后执行，或指出要修改的项。确认后我会运行 `prepare_run` 写入运行文件（不会直接提交
> Slurm，除非你明确同意）。
>
> This is the complete plan, including the Q question table and the E question table. Confirm execution, or say what to change, before `prepare_run`.

```yaml
version: "1.0"
confirmed_by_user: false
goal: footprint_motif           # footprint_only | footprint_motif | footprint_evaluate
                                # | gwas_ldsc | gwas_gchromvar | gwas_full
motif_mode: both                # annotated | denovo | both
assay: DNase                    # DNase | ATAC | scATAC | deaminase
library_mode: bulk              # bulk | single_cell
sample_name: user_K562_DNase
cell_line: K562
data_source: user_paths         # user_paths | encode_search | sra_search | benchmark_template
paths:                          # Q5
  bam: /data/user/K562.dnase.bam
  peaks: /data/user/K562.peaks.narrowPeak
scatac:                         # Q5b / Q5c (assay == scATAC)
  aggregation_mode: by_celltype # library | by_celltype | merge_all
  cell_types: [all]
  cell_types_confirmed_by_user: true
  pseudo_bulk_paired_end: true
  min_cells: 50
depth:                          # Q6
  unit: reads                   # reads | cells | sites | unknown
  estimated: 45000000
  pct_of_benchmark_100: 90
  downsample_pct: 100           # 100 75 50 25 10 5 1
  seed: 0
qc:
  genome: hg38
  bam_ok: true
  peaks_ok: true
  has_chip_for_eval: false
  warnings: []
  blockers: []
runtime: slurm                  # Q7: local_debug | slurm
resources:                      # Q8
  cpus: 16
  gpu_available: false
  max_wall_hours: 12
  apptainer_ok: true
priority: balanced              # Q9: speed | accuracy | balanced | robustness
evaluate:                       # Q10 / Q10b / Q11
  enabled: false
  confirmed_with_user: false
  metrics_axis: footprint_auprc # footprint_auprc | mpbs_peak | both (when enabled)
  chip_source: none             # none | benchmark_default | user_path | encode_search
gwas:                           # Q12 (when goal is gwas_*)
  extend_bp: 0                  # 0 = fps0 (default); 50 = legacy fps50 flank
  extend_bp_confirmed_by_user: false
phenotype:                      # Q21 (when goal is gwas_*)
  table: conversation           # or a TSV path
  phenotypes: [ad, bd, sleep]   # named in the conversation; data paths optional here
  confirmed_by_user: false      # confirm_phenotype_table
plan: {}                        # filled by Phase 5
```

A scATAC + GWAS example differs only in `goal: gwas_full`, `priority: accuracy`,
`max_wall_hours: 48`, and `scatac.h5ad` + the three `h5ad_obs_*` keys. The
machine-readable session record for the GSE244618 run is
[`sessions/gse244618_brain_scatac_questions.json`](sessions/gse244618_brain_scatac_questions.json).

### Recommendation (Phase 5)

```markdown
## 推荐方案

**首选：{label}** (`{tool_key}`)

| 维度 | 说明 |
|------|------|
| 准确性 | {auprc summary from TSV} |
| 速度 | core ~{hours}h, {cpus} CPU |
| 稳健性 | {robustness_rank or Subsampling stability} |
| 限制 | {GPU / deaminase / depth caveats} |

**备选**
1. {alt1} — {one-line trade-off}
2. {alt2} — {one-line trade-off}

**执行计划**
- profile: `{profile}`
- steps: {prep → caller → …}
- evaluate: {enabled / skipped — if enabled, chip from {source}, ETA ~{hours}h}
- 下一步: `prepare_run` → 确认后 `submit_job`

是否采用首选？（可改选备选或调整 priority）
```

Fill `request_plan` / recommendation fields (`recommended_tool`, `recommended_tool_key`, `alternates`, `profile`,
`prep_steps`, and the ordered workflow steps. The agent then runs `prepare_run` (writes
files, no submit) and, only after confirmation, `submit_job`.
