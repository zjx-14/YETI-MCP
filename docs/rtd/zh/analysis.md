# 流程

对话就是界面。下面的工具名是你同意之后服务会调用的名称。你可以用普通说法表达同样的内容。

## 计划需要的信息

| 项目 | 需要提供 |
| --- | --- |
| 实验类型 | ATAC-seq、DNase-seq、scATAC 或 deaminase |
| 读段 | BAM、CRAM、SAM 或 `fragments.tsv.gz` |
| Peak | 已有的 peak 文件，或允许服务调用 peak |
| 基因组 | 版本；任何依赖基因组的步骤之前，要在对话里确认 |
| 目标 | 准确性、稳健性、时间、内存，或这几项的平衡 |
| 运行位置 | 本机，或者集群主机、工作目录和 Slurm 分区 |
| 容器运行时 | Docker 或 Apptainer，在 caller 启动前选定 |

准备步骤接受 CRAM、普通或 gzip 压缩的 SAM，以及 10x fragments，并把 peak 文件改写成 10 列 narrowPeak。读段和 peak 之间的染色体命名会被对齐。`chr1` 和 `1` 无法修复的不一致会终止运行，而不会返回一个空 BED。

## 推荐

实验类型和目标明确之后再请求 caller。目录会返回一份不依赖 motif 的名单和一份依赖 motif 的名单。从展示给你的名单里选一个名称。这两个家族不会合并成一份排序。空的那一份仍是一个空列表。

已发表的、不依赖 motif 的名单是 ACCESS-ATAC、ChromBPNet、DNase2TF、Footprint-tools、HINT、Neph、Wellington 和 scPrinter。已发表的、依赖 motif 的名单是 BinDNase、CENTIPEDE、FLR、MILLIPEDE、PIQ、TOBIAS 和 msCentipede。这是名单成员，不是名次。某一篇文库的顺序要在你请求推荐时才计算。一次完成运行的排名见 {doc}`demo`。

## 单细胞和脱氨酶

单细胞 fragments 会先汇总成伪批量 BAM，再交给 bulk caller。脱氨酶文库可以转换成伪切割位点，供切割位点类 caller 使用。ACCESS-ATAC 使用原始脱氨酶样本，不使用展开后的伪切割位点文件。

## 确认之后

只有已确认的计划会运行。你看到的名称是这份计划的阶段，setup 在最前。拟合的 caller 时间按你确认的基因组里所选染色体所占比例计算。依赖 motif 的 caller 还会按这次的 motif 数量相对该细胞系 benchmark 面板再缩放。

常见顺序是：

1. 创建你批准的工作目录。
2. 准备计划中列出的参考文件、motif 扫描和镜像。
3. 准备读段和 peak。
4. 在对应镜像里运行 caller。
5. 收集 `footprints.bed`。
6. 只有计划里包含时，才运行 motif 注释、评估或遗传富集。

步骤按这个顺序一次只做一步。上一步结束之后，下一步才开始。结束指完成或跳过。下载在进程退出并且预期文件已经在磁盘上之前，仍算正在进行。失败的步骤不会开始下一步。

在 Slurm 上，一个进度作业提交后续阶段并等待它们结束。对话断开时，这个作业仍会继续。用服务返回的作业号查询状态。

## 示例

一次已经跑完的 bulk demo，包括要求、返回和文件，见 {doc}`demo`。
