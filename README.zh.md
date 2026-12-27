# YETI-MCP

YETI（Your Expert Transcription-factor footprinting Intelligence）

[English](README.md)

## 简介

转录因子足迹分析从染色质可及性数据出发，标出蛋白结合的短区间。ATAC-seq、DNase-seq、scATAC-seq 和 deaminase-based assay 文库都可以带有这个信号。YETI-MCP 把调用工具的选择放在一次对话里：你说明实验、文件，以及更看重准确性、稳健性、时间、内存，还是这几项的平衡。它推荐调用工具，把使用模体的方法和不使用模体的方法分开，并在你接受之后于本机或集群上运行。

中文教程在 <https://yeti-mcp.readthedocs.io/en/latest/zh/>。英文教程在 <https://yeti-mcp.readthedocs.io/en/latest/>。

## 要求与安装

需要 Linux 或 macOS、bash、curl、tar，以及 Cursor 这类 MCP 客户端。第一次安装需要网络。调用工具由容器镜像提供。运行调用工具时使用 Docker 或 Apptainer。作业在集群上运行时使用 SSH 和 Slurm。

从 [`main` 源码包](https://github.com/zjx-14/YETI-MCP/archive/refs/heads/main.tar.gz)下载并进入解压后的目录。这个目录里有 `scripts/setup_mcp_venv.sh` 和 `RELEASE.json`。

```bash
curl -fsSL -o yeti-mcp-source.tar.gz https://github.com/zjx-14/YETI-MCP/archive/refs/heads/main.tar.gz
tar -xzf yeti-mcp-source.tar.gz
cd YETI-MCP-main
scripts/setup_mcp_venv.sh
scripts/run_yeti_mcp.sh --check
```

检查写在标准错误上，内容包含 `identity=ok`。没有这一行就先停下来。被拒绝的进程打印 `identity=rejected`，并且不会启动服务。

把客户端示例复制到 Cursor 读取的文件，然后在 Cursor 里打开同一个根目录。`.cursor/` 留在本机。

```bash
mkdir -p .cursor
cp config/cursor/mcp.example.json .cursor/mcp.json
```

`config/cursor/mcp.example.json` 登记 `yeti-footprint` 和 `yeti-hpc-slurm`。从客户端重新加载 MCP。MCP 面板里能看到这两个服务。示例里的站点文件是本机、Docker、没有队列。集群见[配置](https://yeti-mcp.readthedocs.io/en/latest/zh/configuration.html)。安装检查的说明在[安装](https://yeti-mcp.readthedocs.io/en/latest/zh/installation.html)。

### 输入文件

* 染色质可及性文件，例如 BAM 或单细胞片段。
* 实验类型和基因组版本。
* 已有的峰文件。没有的话，可以放进计划里再调用。
* 所选调用工具使用模体时，需要模体数据库。

### 怎么跟模型说

在客户端里说明数据在哪里、作业在哪里跑、要哪一个调用工具。阅读计划，在下载或提交之前表示同意。同意之后，步骤按顺序进行：上一步结束才开始下一步，失败的步骤不会开始下一步。安装之后的对话在[快速开始](https://yeti-mcp.readthedocs.io/en/latest/zh/quickstart.html)。顺序在[分析](https://yeti-mcp.readthedocs.io/en/latest/zh/analysis.html)。

## 输出

表格和图片写在运行目录旁边。主要结果是足迹 BED，以及该调用工具分数字段的简短说明。你要求了模体注释、评估或富集时，会一并写出这些表。文件列表在[输出](https://yeti-mcp.readthedocs.io/en/latest/zh/outputs.html)。

## 引用

将本软件引用为 YETI-MCP。YETI 的全称是 Your Expert Transcription-factor footprinting Intelligence。版本以 `RELEASE.json` 为准。

## 许可证

[MIT](LICENSE)。
