# 输出

结果写在执行主机上、你确认过的运行目录里，不写进发布目录。

## Caller 结果

| 文件 | 内容 |
| --- | --- |
| `footprints.bed` | 调用出的区间 |
| `footprints.summary.json` | 区间数量、宽度、格式检查，以及分数列的含义 |

分数列的含义并不对每个 caller 都相同。有的 caller 分数越高越强，至少有一个是越负越强。摘要文件会记下刚刚跑的那个 caller 采用的是哪一种，后面的表格不需要猜测。一次完成运行的摘要见 {doc}`demo`。

BED 里的染色体名沿用你提供的名称。仅为了让 caller 读取 BAM 而做的重命名，会在返回文件之前改回去。

同一次处理会数区间，并把 `footprints.summary.json` 写在 BED 旁边。摘要记下区间数、因格式错误丢掉的行、宽度中位数和总宽度、染色体条数，以及这个 caller 的分数含义。

## 后续步骤

计划里包含这些步骤时，还会有：

- BED 旁边的 motif 注释表
- footprint 回收的评估指标
- 遗传富集请求对应的 LDSC 或 g-chromVAR 表
- 有输入的图会输出 PNG 和 PDF

`summarize_run` 把表和图收进 `results_summary/`，并写 `SUMMARY.md` 和 `summary.html`。这次运行没有产生的图会记为跳过，不会画成空白图。

## 运行报告

一次完成的运行也可以附带笔记本。示例见[运行报告](run_reports/index.md)。

## 失败

准备或 caller 步骤失败时，错误留在运行目录的作业日志里，并且不会开始下一步。服务不会用一个空的成功文件替换失败的 BED。用提交时返回的作业号查询状态。
