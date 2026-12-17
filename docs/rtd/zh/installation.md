# 安装

教程发布在 <https://yeti-mcp.readthedocs.io/en/latest/>。从 [YETI-MCP](https://github.com/zjx-14/YETI-MCP) 的 [`main` 源码包](https://github.com/zjx-14/YETI-MCP/archive/refs/heads/main.tar.gz)下载并进入解压后的目录。这个目录里有 `scripts/setup_mcp_venv.sh` 和 `RELEASE.json`。

## 你要做的事

需要 Linux 或 macOS、`bash`、`curl`、`tar`，以及第一次安装时的网络。运行 caller 时需要 Docker 或 Apptainer。作业在集群上运行时需要 SSH 和 Slurm。

```bash
curl -fsSL -o yeti-mcp-source.tar.gz https://github.com/zjx-14/YETI-MCP/archive/refs/heads/main.tar.gz
tar -xzf yeti-mcp-source.tar.gz
cd YETI-MCP-main
scripts/setup_mcp_venv.sh
scripts/run_yeti_mcp.sh --check
```

检查结果打印在 stderr 上，内容包含 `identity=ok`。没有这一行就先停下来。这一行只有在进程、检出目录和解释器一致时才会写出。被拒绝的进程打印 `identity=rejected`，并且不会启动服务。

```python
def run_startup_check() -> int:
    errors = authorize_process()
    print(startup_diagnostics(), file=sys.stderr)
    if errors:
        for item in errors:
            print(f"identity=rejected {item}", file=sys.stderr)
        return 1
    print("identity=ok", file=sys.stderr)
    return 0
```

检查提示缺少解释器时，再运行一次 `scripts/setup_mcp_venv.sh`。匹配的环境会被继续使用。

## 连接你的客户端

继续使用你已经在用的模型。YETI-MCP 不接收模型名称或 API 密钥。把 `config/cursor/mcp.example.json` 里的两个程序登记到客户端。每个服务在连接时带上自己的使用规则。Cursor 会把这些规则交给当前加载的模型。其他客户端在实现 MCP 的这一部分时也同样交给模型。

| 客户端 | 你要设置的内容 |
| --- | --- |
| Cursor | 把 `config/cursor/mcp.example.json` 复制为 `.cursor/mcp.json`。打开这个根目录。`${workspaceFolder}` 就是该目录。 |
| 其他 stdio 客户端 | 命令是示例文件里每个脚本的绝对路径。 |

```bash
mkdir -p .cursor
cp config/cursor/mcp.example.json .cursor/mcp.json
```

这个示例登记 `yeti-footprint` 和 `yeti-hpc-slurm`。重新加载 MCP 之后，面板里能看到这两个服务。`.cursor/` 留在本机。

示例里的站点文件表示本机、Docker、没有队列。集群改用 {doc}`configuration` 里的文件，并设置 `HPC_SSH_HOST` 和 `HPC_SLURM_PARTITION`。

这两个脚本通过 stdio 传输 MCP。它们不监听端口。

改完这个文件之后，从客户端的 MCP 控件重新加载服务。
