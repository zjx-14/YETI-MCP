# YETI-MCP

## Introduction

Transcription-factor footprinting usually starts from chromatin-accessibility data and tries to mark the short intervals where a protein was bound. ATAC-seq, DNase-seq, single-cell ATAC, and deaminase libraries can all carry that signal, but the callers differ in what they need and how they should be run. YETI-MCP keeps that choice in one conversation. You describe the assay, the files, and whether you care about accuracy, robustness, time, memory, or a balance of those. It recommends a caller, separates methods that use motifs from methods that do not, and runs the one you accept on your own machine or on a cluster.

The longer tutorial, in English and Chinese, is in [`docs/rtd/`](docs/rtd/index.md).

## Requirements and installation

Linux or macOS, bash, and an MCP client such as Cursor. The first installation uses the network. Caller software is provided by container images. Use Docker or Apptainer when a caller runs, and SSH with Slurm when the job runs on a cluster.

Clone this repository from GitHub and enter its top directory. That directory contains `scripts/setup_mcp_venv.sh` and `RELEASE.json`.

```bash
git clone <github-url>
cd <repository-directory>
scripts/setup_mcp_venv.sh
scripts/run_yeti_mcp.sh --check
```

The check writes `identity=ok` on stderr. Stop if that line is absent. A rejected process prints `identity=rejected` and does not start the server.

Copy the client example into the file Cursor reads, then open this same top directory in Cursor. `.cursor/` stays on your machine.

```bash
mkdir -p .cursor
cp config/cursor/mcp.example.json .cursor/mcp.json
```

`config/cursor/mcp.example.json` registers `yeti-footprint` and `yeti-hpc-slurm`. Reload MCP from the client. The MCP panel lists both servers. The site file in that example is this machine, Docker, and no queue. A cluster uses [`docs/rtd/configuration.md`](docs/rtd/configuration.md).

Details of the identity check are in [`docs/rtd/installation.md`](docs/rtd/installation.md).

### Input files

* A chromatin-accessibility file, such as BAM or single-cell fragments.
* The assay and the genome build.
* A peak file, if you already have one. Otherwise peaks can be called as part of the plan.
* A motif database, when the chosen caller uses motifs.

### How to talk to the model

In the client, say where the data are, where the job should run, and which caller you want. Read the plan and agree before any download or submission. The conversation after installation is in [`docs/rtd/quickstart.md`](docs/rtd/quickstart.md).

## Outputs

Tables and plots are written in a folder next to the run. The main result is a BED of called footprints, together with a short summary of what the score means for that caller. Motif annotation, evaluation, and enrichment tables are added when you asked for them. The file list is in [`docs/rtd/outputs.md`](docs/rtd/outputs.md).

## Citation

Cite this software as YETI-MCP, using the version recorded in `RELEASE.json`.

## License

[MIT](LICENSE).

## 中文

转录因子足迹分析从染色质可及性数据出发，标出蛋白结合的短区间。ATAC-seq、DNase-seq、单细胞 ATAC 和 deaminase 文库都可以带有这个信号。YETI-MCP 把 caller 的选择放在一次对话里：你说明实验、文件，以及更看重准确性、稳健性、时间、内存，还是这几项的平衡。它推荐 caller，把使用 motif 的方法和不使用 motif 的方法分开，并在你接受之后于本机或集群上运行。

长教程在 [`docs/rtd/zh/`](docs/rtd/zh/index.md)。

需要 Linux 或 macOS、bash，以及 Cursor 这类 MCP 客户端。第一次安装需要网络。Caller 软件由容器镜像提供。运行 caller 时使用 Docker 或 Apptainer。作业在集群上运行时使用 SSH 和 Slurm。

从 GitHub 克隆本仓库并进入根目录。这个目录里有 `scripts/setup_mcp_venv.sh` 和 `RELEASE.json`。

```bash
git clone <github-url>
cd <repository-directory>
scripts/setup_mcp_venv.sh
scripts/run_yeti_mcp.sh --check
```

检查写在 stderr 上，内容包含 `identity=ok`。没有这一行就先停下来。被拒绝的进程打印 `identity=rejected`，并且不会启动服务。

把客户端示例复制到 Cursor 读取的文件，然后在 Cursor 里打开同一个根目录。`.cursor/` 留在本机。

```bash
mkdir -p .cursor
cp config/cursor/mcp.example.json .cursor/mcp.json
```

`config/cursor/mcp.example.json` 登记 `yeti-footprint` 和 `yeti-hpc-slurm`。从客户端重新加载 MCP。MCP 面板里能看到这两个服务。示例里的站点文件是本机、Docker、没有队列。集群见 [`docs/rtd/zh/configuration.md`](docs/rtd/zh/configuration.md)。安装检查的说明在 [`docs/rtd/zh/installation.md`](docs/rtd/zh/installation.md)。

### 输入文件

* 染色质可及性文件，例如 BAM 或单细胞 fragments。
* 实验类型和基因组版本。
* 已有的 peak 文件。没有的话，可以放进计划里再调用。
* 所选 caller 使用 motif 时，需要 motif 数据库。

### 怎么跟模型说

在客户端里说明数据在哪里、作业在哪里跑、要哪一个 caller。阅读计划，在下载或提交之前表示同意。安装之后的对话在 [`docs/rtd/zh/quickstart.md`](docs/rtd/zh/quickstart.md)。

### 输出

表格和图片写在运行目录旁边。主要结果是 footprint 的 BED，以及该 caller 分数字段的简短说明。你要求了 motif 注释、评估或富集时，会一并写出这些表。文件列表在 [`docs/rtd/zh/outputs.md`](docs/rtd/zh/outputs.md)。

### 引用

将本软件引用为 YETI-MCP，版本以 `RELEASE.json` 为准。许可证是 [MIT](LICENSE)。
