# Configuration

Shipped defaults live in `mcp-footprinting-agent/config/config.yaml`: this machine, no queue, and an empty container runtime. The server refuses a container job while that runtime is empty.

## Choose a site file

Set `FOOTPRINT_MCP_CONFIG` to one file:

| File | Use it for |
| --- | --- |
| `config/site/workstation.example.yaml` | This machine, no SSH, no Slurm |
| `config/site/docker.example.yaml` | Docker on this machine |
| `config/site/hpc.example.yaml` | SSH, Slurm, and Apptainer |

Copy the example and edit the copy. Keep the host name, account paths, and filled work directory out of git.

A local mode with an SSH host is rejected. SSH with an empty host is rejected. Slurm with an empty partition is rejected. Loading the file does not fill those in.

```python
remote_id = str(execution.executor_id or "").strip() or str(execution.ssh_host or "").strip()
if execution.mode == "ssh" and not remote_id:
    raise ConfigLoadError("execution.mode is 'ssh' but executor_id is empty")
if execution.mode == "local" and str(execution.ssh_host or "").strip():
    raise ConfigLoadError("execution.mode is 'local' but ssh_host is set")
if execution.scheduler == "slurm" and not str(execution.slurm.partition or "").strip():
    raise ConfigLoadError("execution.scheduler is 'slurm' but slurm.partition is empty")
```

## HPC server

Local execution:

```bash
HPC_TRANSPORT=local HPC_SCHEDULER=none
```

A cluster also needs:

```bash
HPC_SSH_HOST=<cluster-login>
HPC_SLURM_PARTITION=<partition>
```

Neither variable has a default. The work directory is an absolute path you name in the conversation. It is not taken from the example file.

## Work directory

`FOOTPRINT_MCP_RUNS_ROOT`, when you set it, is the workspace root on the execution host. The server derives cache, reference, and run directories under that root and shows them before creating anything.

`FOOTPRINT_MCP_WORKDIR`, when you set it, must be the release directory. Relative config paths resolve against it.

## Runtime boundaries

`YETI_RUNTIME_ROOT`, when set, must stay inside the release directory. The launcher refuses another checkout's Python. `PYTHONPATH` is set to `mcp-footprinting-agent`. If you set `PYTHONPATH` yourself, that directory is the first entry.

Direct pins include `mcp==2.3.0` and `PyYAML==6.0.3`. A different install is reported as runtime drift, and prepare or submit is then refused.

## Images

Image names and tags live in `mcp-footprinting-agent/registry/`. A pulled Apptainer image records its lock digest beside the file. Pulls happen on the machine that has network access. A Slurm compute node is not assumed to have one.

## Submit switch

`submit_job` calls `sbatch` after that tool's confirmation. There is no `ALLOW_SUBMIT` process switch.
