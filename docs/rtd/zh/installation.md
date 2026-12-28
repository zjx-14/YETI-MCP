# 安装

从 [YETI-MCP 项目](https://github.com/zjx-14/YETI-MCP)下载源码包，并进入解压后的目录。这个目录里有 `scripts/setup_mcp_venv.sh` 和 `RELEASE.json`。

## 你要做的事

需要 Linux 或 macOS、`bash`、`curl`、`tar`，以及第一次安装时的网络。运行调用工具时需要 Docker 或 Apptainer。作业在集群上运行时需要 SSH 和 Slurm。

```bash
curl -fsSL -o yeti-mcp-source.tar.gz https://github.com/zjx-14/YETI-MCP/archive/refs/heads/main.tar.gz
tar -xzf yeti-mcp-source.tar.gz
cd YETI-MCP-main
scripts/setup_mcp_venv.sh
scripts/run_yeti_mcp.sh --check
```

检查结果打印在标准错误上，内容包含 `identity=ok`。没有这一行就先停下来。这一行只有在进程、检出目录和解释器一致时才会写出。被拒绝的进程打印 `identity=rejected`，并且不会启动服务。

检查提示缺少解释器时，再运行一次 `scripts/setup_mcp_venv.sh`。匹配的环境会被继续使用。

## 连接你的客户端

继续使用你已经在用的模型。YETI-MCP 不接收模型名称或 API 密钥。任何能与语言模型对话的 MCP 客户端都可以运行这两个服务。

登记两个标准输入输出服务。每个服务在连接时带上自己的使用规则。客户端把这些规则交给当前加载的模型。完成其中一种登记，就可以开始使用。

### 要填写的值

发布目录是包含 `scripts/run_yeti_mcp.sh` 的解压目录。进入该目录并打印绝对路径：

```bash
pwd
```

| 名称 | 含义 |
| --- | --- |
| 发布目录 | `pwd` 打印出的绝对路径 |
| 集群登录节点 | SSH 主机。只有集群运行才需要 |
| 分区 | Slurm 分区。只有集群运行才需要 |

登记里的每个 `command` 和每个文件路径都是绝对路径。保存前，把每一处 `/ABS/PATH` 换成发布目录。

集群先按 {doc}`configuration` 复制并修改站点文件。然后在下面的打印命令中加上 `--cluster --ssh-host <集群登录节点> --partition <分区> --site /ABS/PATH/site.yaml`。

### 方式一：打印 JSON 并粘贴

客户端用 `mcpServers` 保存服务时：

```bash
scripts/print_mcp_config.sh
```

客户端用 `servers` 保存服务时：

```bash
scripts/print_mcp_config.sh --format servers
```

把打印出的 JSON 贴进客户端的 MCP 设置。

### 方式二：填写客户端的服务表单

按服务打印字段：

```bash
scripts/print_mcp_config.sh --format fields
```

在客户端里添加两个标准输入输出服务。使用打印出的 `command`，`args` 留空，并抄写每一行 `env`。服务名是 `yeti-footprint` 和 `yeti-hpc-slurm`。

### 方式三：复制本页的 JSON

本机 `mcpServers` 登记的形状如下。把 `/ABS/PATH/YETI-MCP-main` 换成发布目录：

```json
{
  "mcpServers": {
    "yeti-hpc-slurm": {
      "command": "/ABS/PATH/YETI-MCP-main/scripts/run_yeti_hpc_mcp.sh",
      "args": [],
      "env": {
        "HPC_MCP_TOOLSET_REV": "10-20261202b",
        "HPC_TRANSPORT": "local",
        "HPC_SCHEDULER": "none"
      }
    },
    "yeti-footprint": {
      "command": "/ABS/PATH/YETI-MCP-main/scripts/run_yeti_mcp.sh",
      "args": [],
      "env": {
        "FOOTPRINT_MCP_TOOLSET_REV": "55-20261203b",
        "FOOTPRINT_MCP_CONFIG": "/ABS/PATH/YETI-MCP-main/mcp-footprinting-agent/config/site/workstation.example.yaml",
        "FOOTPRINT_MCP_MODE": "local",
        "FOOTPRINT_MCP_SCHEDULER": "none"
      }
    }
  }
}
```

如果客户端使用 `servers`，保留同样的两个服务对象，给每个对象加上 `"type": "stdio"`，并放在 `servers` 下面。

### 方式四：交给客户端里的模型

把本页和发布目录的绝对路径交给模型，请它按该客户端使用的格式写出登记。登记仍使用本页的两个服务名、两条命令和相应环境。

### 两个服务都需要的字段

| 服务 | 命令 | 环境 |
| --- | --- | --- |
| `yeti-footprint` | `<发布目录>/scripts/run_yeti_mcp.sh` | `FOOTPRINT_MCP_CONFIG`、`FOOTPRINT_MCP_MODE`、`FOOTPRINT_MCP_SCHEDULER` |
| `yeti-hpc-slurm` | `<发布目录>/scripts/run_yeti_hpc_mcp.sh` | `HPC_TRANSPORT`、`HPC_SCHEDULER`。集群还要设置 `HPC_SSH_HOST` 和 `HPC_SLURM_PARTITION` |

`args` 是空列表。打印命令写到标准输出。它们不写客户端设置文件，也不启动服务。

### 保存并重新加载

从客户端的 MCP 控件重新加载这两个服务。客户端随后列出 `yeti-footprint` 和 `yeti-hpc-slurm`。然后继续看 {doc}`quickstart`。

这两个脚本通过标准输入输出传输 MCP。它们不监听端口。

本机站点文件表示本机、Docker、没有队列。集群设置见 {doc}`configuration`。
