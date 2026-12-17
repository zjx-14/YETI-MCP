# HPC SLURM MCP

Standalone MCP server for running locally developed scripts on HPC compute nodes,
including GPUs. It has no dependency on the footprinting MCP, its registry,
containers, configuration, or benchmark pipeline.

Requires Python 3.10+, the MCP Python SDK, and — for cluster jobs — access to a
SLURM submission host. The same server also runs workloads on the local machine
without Slurm.

In the YETI monorepo, Cursor starts this server with `scripts/run_yeti_hpc_mcp.sh`.
That script uses the same shared core interpreter as Footprint MCP
(`requirements-runtime-core.lock`). `requirements.txt` here still names
`mcp==2.3.0`; it is not a second environment. Create the runtime with
`scripts/setup_mcp_venv.sh` (see the repository README).

```bash
scripts/run_yeti_hpc_mcp.sh
# This laptop, stated explicitly:
HPC_TRANSPORT=local HPC_SCHEDULER=none scripts/run_yeti_hpc_mcp.sh
# Cluster (SSH + sbatch). Host and partition are required; neither has a default.
HPC_TRANSPORT=ssh HPC_SSH_HOST=your-ssh-host HPC_SCHEDULER=slurm \
  HPC_SLURM_PARTITION=your-partition scripts/run_yeti_hpc_mcp.sh
```

## Executors

Omit `HPC_EXECUTORS_FILE` and the server uses
`~/.cache/yeti-mcp/executors.local.json` (`YETI_HOST_STATE_DIR` selects another
directory outside the checkout). On first use it creates that file with a
`local` executor when the file is missing. A path inside the checkout is not
used. An older `config/executors.local.json` in the checkout is copied once
into the host file if the host file does not exist yet.

The `register_executor` tool can add or update entries
at runtime (`target`: `local`, an SSH `Host` alias from `~/.ssh/config`,
or a hostname/IP). Each executor has its own
`executor_id`, transport (`local` or `ssh`), scheduler (`none` or `slurm`), SSH
alias, working directory, and partition. SSH aliases come
from the user's SSH config. Do not put private keys or passwords in the file.

`remote_env` is exported into every command this server runs.
`list_executors` shows only the variable names. `inspect_executor` also
returns the values. The submission shell is not assumed to survive into a
quoted batch script; a caller that needs those variables inside a job puts
them in the command it submits.

`default_executor` is optional. When it is unset, every execution tool requires
`executor_id`. When it is set, a direct call that omits `executor_id` selects
that executor and no other host. Footprint execution does not use this
default: it sends an explicit `executor_id` or does not call. A call never
substitutes a different host. With no file, `HPC_TRANSPORT`, `HPC_SSH_HOST`, `HPC_SCHEDULER`,
and `HPC_SLURM_PARTITION` define exactly one executor named by `HPC_EXECUTOR_ID`
(default `default`).

```bash
HPC_EXECUTORS_FILE=/path/to/executors.local.json python3 server.py
```

The server uses stdio. A fresh client config stays local. Copy
`.cursor/mcp.hpc.example.json` over `.cursor/mcp.json` only when this workspace
should target a cluster, and replace `your-ssh-host` and `your-partition`, or
set `HPC_EXECUTORS_FILE` instead. `.cursor/mcp.local.json` is gitignored for a
private copy of that profile. Cursor reads `mcp.json`, not the example or the
local file.

```json
{
  "mcpServers": {
    "hpc-slurm": {
      "command": "python3",
      "args": ["/absolute/path/mcp-hpc-slurm/server.py"],
      "env": {"HPC_TRANSPORT": "local", "HPC_SCHEDULER": "none"}
    }
  }
}
```

When the agent and MCP server run on an HPC login node, set
`HPC_TRANSPORT=local` with `HPC_SCHEDULER=slurm` and `HPC_SLURM_PARTITION`.
That invokes SLURM directly, without SSH; workloads still run on compute nodes
via `sbatch`. SSH transport without `HPC_SSH_HOST` is rejected before any
connection. `HPC_SCHEDULER=none` never calls `sbatch`, `squeue`, or `sacct`.
`submit_remote_slurm_job` rejects a missing partition before it builds the
`sbatch` command. A raw `sbatch file.sbatch` is outside this server: Slurm
reads `#SBATCH` first and can place that job on the cluster default partition.

To run the script on this machine instead of the queue, set
`HPC_SCHEDULER=none` (alias `local`) and `HPC_TRANSPORT=local`, or pass
`scheduler="none"` on `submit_code` / `submit_local_script`. Detached jobs
return `job_id` like `pid:12345`; monitor them with
`monitor_remote_slurm_job(job_id=..., run_dir=...)`. SSH mode uses your SSH
config, including jump hosts, and requires working noninteractive authentication.
The login shell loads the site's SLURM environment when scheduler=slurm.

## Tools

| Tool | Purpose |
| --- | --- |
| `register_executor` | Add or update one executor in `HPC_EXECUTORS_FILE` (runtime declaration) |
| `list_executors` | List configured executors without connecting |
| `inspect_executor` | Show one executor and any missing settings |
| `test_executor` | Probe one executor's identity |
| `discover_executor` | Report commands that executor does not have |
| `execute_command` | Run one command on one executor |
| `connect_hpc` | Check one executor and, when its scheduler is slurm, SLURM commands |
| `submit_local_script` | Transfer a script from this machine and submit it on one executor |
| `submit_code` | Transfer supplied source text and submit it on one executor |
| `submit_remote_slurm_job` | Submit an existing batch script on one executor |
| `monitor_remote_slurm_job` | Query the executor that owns the job |
| `cancel_job` | Cancel the job on the executor that owns it |
| `read_remote_log` | Fetch the last lines of a log from that executor |
| `sync_directory` | Copy a local directory to one executor |
| `fetch_remote_file` | Copy one file from one executor back to this machine |

## Local development → GPU execution

Run your script locally first, for example `python3 analysis.py input.tsv`.
Then call this MCP tool with the corresponding remote data path:

```json
{
  "local_script_path": "/local/project/analysis.py",
  "work_dir": "/path/on/execution/host/project",
  "interpreter": "python3",
  "script_args": ["/path/on/execution/host/project/input.tsv"],
  "options": {
    "job-name": "analysis",
    "partition": "your-partition",
    "gres": "gpu:1",
    "cpus-per-task": "4",
    "mem": "16G",
    "time": "00:30:00"
  },
  "environment_setup": "source /path/to/conda.sh\nconda activate gpu-env",
  "dry_run": true
}
```

`dry_run=true` returns a reviewable preview without uploading or submitting.
Use `false` to execute. Slurm submission requires `options.partition` or
`HPC_SLURM_PARTITION`; an omitted partition is rejected and is not taken from
the cluster. GPUs are requested explicitly. Use `bash` or `Rscript` as the
interpreter for those languages.

Each submission stores the unchanged source and a Bash batch wrapper under
`work_dir/.hpc-slurm/<unique-id>/`. The result includes the job ID, source path,
and stdout/stderr patterns. Pass the job ID to `monitor_remote_slurm_job`; replace
`%j` in a log pattern with the ID before calling `read_remote_log`.

Only the source script is transferred. Input data, imported project files,
packages, GPU libraries and environments must exist on the HPC. The remote
working directory is added to `PYTHONPATH`; paths relative to `__file__` refer to
the uploaded script's directory. For existing `.sbatch` files with directives,
use `submit_remote_slurm_job`; the local-script tool wraps executable source and
does not interpret embedded `#SBATCH` directives.

Monitoring is on demand and returns both live queue rows and accounting rows.
An empty result is not proof of completion: accounting can lag or expire.
Submission timeouts are ambiguous and are never retried automatically; check the
queue before retrying. Generated files and logs are retained for inspection.

## Verification

```bash
python3 -m unittest discover -s tests -v
python3 examples/smoke.py
```

The opt-in `tests/live_smoke.py --submit` exercises the actual MCP stdio protocol,
uploads the same example script to the configured test HPC, and requests a single
GPU for at most two minutes. `--monitor` retrieves its status and logs using the
stored `live_smoke_result.json`. The harness has this repository's HPC test paths
and partition explicitly set; adjust them for another cluster. It refuses a
second submission while that record exists.
