# Installation

Download the source package from the [YETI-MCP project](https://github.com/zjx-14/YETI-MCP) and enter the unpacked directory. That directory contains `scripts/setup_mcp_venv.sh` and `RELEASE.json`.

## What you do

You need Linux or macOS, `bash`, `curl`, `tar`, and network access the first time. Docker or Apptainer is needed when a caller runs. SSH and Slurm are needed when the job runs on a cluster.

```bash
curl -fsSL -o yeti-mcp-source.tar.gz https://github.com/zjx-14/YETI-MCP/archive/refs/heads/main.tar.gz
tar -xzf yeti-mcp-source.tar.gz
cd YETI-MCP-main
scripts/setup_mcp_venv.sh
scripts/run_yeti_mcp.sh --check
```

The check prints `identity=ok` on stderr. Stop if that line is absent. That line is written only after the process, the checkout, and the interpreter agree. A rejected process prints `identity=rejected` and does not start the server.

Run `scripts/setup_mcp_venv.sh` again when the check says the interpreter is missing. A matching environment is reused.

## Connect your client

Keep the model you already use. YETI-MCP does not take a model name or an API key. Any MCP client that talks to a language model can run these two servers.

Register two stdio servers. Each server sends its operating rules in the connection. The client gives those rules to the loaded model. One completed registration is enough to start.

### Values to fill

The release directory is the unpacked directory that contains `scripts/run_yeti_mcp.sh`. Enter that directory and print its absolute path:

```bash
pwd
```

| Name | Meaning |
| --- | --- |
| release directory | The absolute path printed by `pwd` |
| cluster login | SSH host. Needed only for a cluster run |
| partition | Slurm partition. Needed only for a cluster run |

Every `command` and every file path in the registration is an absolute path. Replace every `/ABS/PATH` with the release directory before you save.

On a cluster, first copy and edit the site file in {doc}`configuration`. Then add `--cluster --ssh-host <cluster-login> --partition <partition> --site /ABS/PATH/site.yaml` to the print commands below.

### Way 1: print JSON and paste it

If the client stores servers under `mcpServers`:

```bash
scripts/print_mcp_config.sh
```

If the client stores servers under `servers`:

```bash
scripts/print_mcp_config.sh --format servers
```

Paste the printed JSON into the client's MCP settings.

### Way 2: fill the client's server form

Print one block per server:

```bash
scripts/print_mcp_config.sh --format fields
```

In the client, add two stdio servers. Use the printed `command`, leave `args` empty, and copy each `env` line. The server names are `yeti-footprint` and `yeti-hpc-slurm`.

### Way 3: copy the JSON on this page

A local `mcpServers` registration has this shape. Replace `/ABS/PATH/YETI-MCP-main` with the release directory:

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

If the client uses `servers`, keep the same two server objects, set `"type": "stdio"` on each, and put them under `servers`.

### Way 4: ask the model in the client

Give this page and the absolute release directory to the model. Ask it to write the registration in the format that client uses. The registration still uses the two server names, the two commands, and the environment on this page.

### Fields both servers need

| Server | Command | Environment |
| --- | --- | --- |
| `yeti-footprint` | `<release directory>/scripts/run_yeti_mcp.sh` | `FOOTPRINT_MCP_CONFIG`, `FOOTPRINT_MCP_MODE`, `FOOTPRINT_MCP_SCHEDULER` |
| `yeti-hpc-slurm` | `<release directory>/scripts/run_yeti_hpc_mcp.sh` | `HPC_TRANSPORT`, `HPC_SCHEDULER`. A cluster also sets `HPC_SSH_HOST` and `HPC_SLURM_PARTITION` |

`args` is an empty list. The print commands write to stdout. They do not write a client settings file, and they do not start a server.

### Save and reload

Reload the two servers from the client's MCP controls. The client then lists `yeti-footprint` and `yeti-hpc-slurm`. After that, continue at {doc}`quickstart`.

The two scripts speak MCP on stdio. They do not listen on a port.

The local site file is this machine, Docker, and no queue. Cluster settings are in {doc}`configuration`.
