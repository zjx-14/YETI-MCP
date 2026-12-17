# Site config overlays

Shipped defaults live in `config/config.yaml` (**no site filesystem paths**).

## Which file to use

| File | Purpose |
|------|---------|
| `workstation.example.yaml` | Public local template: `mode: local`, empty `ssh_host`, `scheduler: none`, empty `runs_root` until the user names an absolute directory |
| `hpc.example.yaml` | Opt-in SSH + Slurm + Apptainer example. It is not loaded unless `FOOTPRINT_MCP_CONFIG` points at it. Replace the host, partition, and `runs_root` |

A local mode with a non-empty `ssh_host` is rejected. SSH with an empty host is rejected. Slurm with an empty partition is rejected. An empty `container_runtime` does not select Apptainer.
| `docker.example.yaml` | Docker fragment: `container_runtime: docker`, `scheduler: none`. Merge it into a full config |
| `workstation-local.yaml` | Private machine file, gitignored. Copy a template and put the real host there |
| `demo-remote-009c.yaml` | Private demo overlay, gitignored. Not loaded unless `FOOTPRINT_MCP_CONFIG` points at that local file |

```bash
export FOOTPRINT_MCP_CONFIG=config/site/workstation.example.yaml
# Private overlay, after copying it:
# export FOOTPRINT_MCP_CONFIG=config/site/workstation-local.yaml
# export FOOTPRINT_MCP_SSH_HOST=your.exec.host
export FOOTPRINT_MCP_RUNS_ROOT=/path/on/exec/host
# When the MCP manager's process cwd is not your workspace:
export FOOTPRINT_MCP_WORKDIR=/path/on/exec/host
```

Relative `paths.runs_root` and relative `FOOTPRINT_MCP_CONFIG` resolve against
`FOOTPRINT_MCP_WORKDIR` when set, otherwise the MCP process cwd. A missing or
unreadable config file prevents the server from starting (no silent defaults).

Do **not** commit `workstation-local.yaml`.

## Bundled prep (not a user-facing repo path)

Under `paths.runs_root` (workdir), defaults are:

| Subdir | Role |
|--------|------|
| `config/` | Generated site config |
| `resources/` | Reference cache |
| `methods/drivers/` | Staged drivers (`sync_drivers`) |
| `methods/pipeline/` | Staged prep tree (`sync_bundled_pipeline` from in-repo vendor) |
| `runs/units/` | Per-run MCP outputs |
| `runs/pipeline/` | Pipeline benchmark units |

Operators set `FOOTPRINT_MCP_RUNS_ROOT` to the workdir root only — no sibling
`benchmark_pipeline` or shared paths outside the tree.

Optional legacy Git prep: set `paths.pipeline_git_url` in **local** overlay only (shipped
template leaves it empty). Default prep is **parity** (`drivers/` + MCP tools).
