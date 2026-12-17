# Installation

The tutorial is published at <https://yeti-mcp.readthedocs.io/en/latest/>. Download the source package from the [`main` archive](https://github.com/zjx-14/YETI-MCP/archive/refs/heads/main.tar.gz) of [YETI-MCP](https://github.com/zjx-14/YETI-MCP) and enter the unpacked directory. That directory contains `scripts/setup_mcp_venv.sh` and `RELEASE.json`.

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

Run `scripts/setup_mcp_venv.sh` again when the check says the interpreter is missing. A matching environment is reused.

## Connect your client

Keep the model you already use. YETI-MCP does not take a model name or an API key. Register the two programs in `config/cursor/mcp.example.json`. Each server sends its operating rules in the connection. Cursor gives those rules to the loaded model. Another host does the same when it implements that part of MCP.

| Client | What you set |
| --- | --- |
| Cursor | Copy `config/cursor/mcp.example.json` to `.cursor/mcp.json`. Open this top directory. `${workspaceFolder}` is that directory. |
| Any other stdio client | The command is the absolute path of each script named in that example. |

```bash
mkdir -p .cursor
cp config/cursor/mcp.example.json .cursor/mcp.json
```

That example registers `yeti-footprint` and `yeti-hpc-slurm`. After you reload MCP, the panel lists both servers. `.cursor/` stays on this machine.

The site file named in that example is this machine, Docker, and no queue. A cluster uses the file in {doc}`configuration`, plus `HPC_SSH_HOST` and `HPC_SLURM_PARTITION`.

The two scripts speak MCP on stdio. They do not listen on a port.

Reload the servers from the client's MCP controls after you change this file.
