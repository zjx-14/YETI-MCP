# 关于 YETI

转录因子足迹是一段较短的开放染色质区间，表示当时有蛋白质结合在那里。ATAC-seq、DNase-seq、单细胞 ATAC 和脱氨酶实验都可以带有这种信号。把信号变成区间的各个 caller，在输入格式、分数含义和计算量上并不相同。

YETI-MCP 把这个选择放进一次 MCP 对话。两个服务在连接时带上使用规则，Cursor 会把这些规则交给它已经加载的模型。模型名称和 API 密钥留在客户端里。

- Footprint 服务读取你给出的实验类型、文件和分析目标。
- 它根据随包提供的 benchmark 目录推荐 caller。不依赖 motif 的 caller 和依赖 motif 的 caller 分成两份名单。
- 在准备基因组、motif 扫描、容器镜像或作业之前，它会先询问。
- HPC 服务在本机执行已确认的计划，或通过 SSH 和 Slurm 执行。

MCP 进程本身是一个较小的 Python 环境。Caller 程序运行在 registry 指定的 Docker 或 Apptainer 镜像里。

## 可以提出的请求

- 为 bulk ATAC、DNase、单细胞 ATAC 或脱氨酶数据推荐 caller
- 在还没有 peak 文件时调用 peak
- 把单细胞 fragments 汇总成伪批量，或把脱氨酶文库转换成伪切割位点
- 得到 footprint BED、分数说明、motif 注释，以及可选的遗传富集步骤
- 得到一份书面运行总结

## 仍由你决定的步骤

服务会展示计划并等待。下载、拉取镜像、创建目录和提交 Slurm 都要在当次对话里明确同意。确认之后才会真正执行 `sbatch`。
