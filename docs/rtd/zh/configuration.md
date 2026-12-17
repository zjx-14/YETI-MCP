# 配置

随发布提供的默认值在 `mcp-footprinting-agent/config/config.yaml`：本机、没有队列、容器运行时为空。容器运行时为空时，服务会拒绝容器作业。

## 选择站点文件

把 `FOOTPRINT_MCP_CONFIG` 指到其中一个文件：

| 文件 | 用途 |
| --- | --- |
| `config/site/workstation.example.yaml` | 本机，没有 SSH，没有 Slurm |
| `config/site/docker.example.yaml` | 本机 Docker |
| `config/site/hpc.example.yaml` | SSH、Slurm 和 Apptainer |

复制示例后再修改副本。主机名、账号路径和填好的工作目录不要提交到 git。

本地模式如果写了 SSH 主机，会被拒绝。SSH 主机为空会被拒绝。Slurm 分区为空会被拒绝。加载文件时不会替你补上这些值。

```python
remote_id = str(execution.executor_id or "").strip() or str(execution.ssh_host or "").strip()
if execution.mode == "ssh" and not remote_id:
    raise ConfigLoadError("execution.mode is 'ssh' but executor_id is empty")
if execution.mode == "local" and str(execution.ssh_host or "").strip():
    raise ConfigLoadError("execution.mode is 'local' but ssh_host is set")
if execution.scheduler == "slurm" and not str(execution.slurm.partition or "").strip():
    raise ConfigLoadError("execution.scheduler is 'slurm' but slurm.partition is empty")
```

## HPC 服务

本机执行：

```bash
HPC_TRANSPORT=local HPC_SCHEDULER=none
```

集群还需要：

```bash
HPC_SSH_HOST=<cluster-login>
HPC_SLURM_PARTITION=<partition>
```

这两个变量都没有默认值。工作目录是你在对话里给出的绝对路径，不从示例文件里取。

## 工作目录

设置 `FOOTPRINT_MCP_RUNS_ROOT` 时，它是执行主机上的工作区根目录。服务会在这个根目录下推导缓存、参考文件和运行目录，并在创建任何目录之前把它们显示出来。

设置 `FOOTPRINT_MCP_WORKDIR` 时，它必须是发布目录。相对配置路径相对它解析。

## 运行时边界

设置 `YETI_RUNTIME_ROOT` 时，它必须留在发布目录内部。启动脚本会拒绝另一个检出目录的 Python。`PYTHONPATH` 被设为 `mcp-footprinting-agent`。如果你自己设置 `PYTHONPATH`，该目录必须是第一项。

直接锁定的版本包括 `mcp==2.3.0` 和 `PyYAML==6.0.3`。安装成其他版本会被报告为运行时漂移，随后准备和提交都会被拒绝。

## 镜像

镜像名和标签在 `mcp-footprinting-agent/registry/`。拉取到的 Apptainer 镜像会在文件旁边记录 lock digest。拉取发生在有网络的机器上。不假定 Slurm 计算节点可以访问网络。

## 提交开关

`submit_job` 在该工具自己的确认之后调用 `sbatch`。没有 `ALLOW_SUBMIT` 进程开关。
