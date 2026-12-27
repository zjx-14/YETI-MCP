# YETI-MCP

YETI (Your Expert Transcription-factor footprinting Intelligence)

[中文](README.zh.md)

## Introduction

Transcription-factor footprinting usually starts from chromatin-accessibility data and tries to mark the short intervals where a protein was bound. ATAC-seq, DNase-seq, scATAC-seq, and deaminase-based assay libraries can all carry that signal, but the callers differ in what they need and how they should be run. YETI-MCP keeps that choice in one conversation. You describe the assay, the files, and whether you care about accuracy, robustness, time, memory, or a balance of those. It recommends a caller, separates methods that use motifs from methods that do not, and runs the one you accept on your own machine or on a cluster.

The tutorial is <https://yeti-mcp.readthedocs.io/en/latest/>. The Chinese edition is <https://yeti-mcp.readthedocs.io/en/latest/zh/>.

## Requirements and installation

Linux or macOS, bash, curl, tar, and an MCP client such as Cursor. The first installation uses the network. Caller software is provided by container images. Use Docker or Apptainer when a caller runs, and SSH with Slurm when the job runs on a cluster.

Download the source package from the [`main` archive](https://github.com/zjx-14/YETI-MCP/archive/refs/heads/main.tar.gz) and enter the unpacked directory. That directory contains `scripts/setup_mcp_venv.sh` and `RELEASE.json`.

```bash
curl -fsSL -o yeti-mcp-source.tar.gz https://github.com/zjx-14/YETI-MCP/archive/refs/heads/main.tar.gz
tar -xzf yeti-mcp-source.tar.gz
cd YETI-MCP-main
scripts/setup_mcp_venv.sh
scripts/run_yeti_mcp.sh --check
```

The check writes `identity=ok` on stderr. Stop if that line is absent. A rejected process prints `identity=rejected` and does not start the server.

Copy the client example into the file Cursor reads, then open this same top directory in Cursor. `.cursor/` stays on your machine.

```bash
mkdir -p .cursor
cp config/cursor/mcp.example.json .cursor/mcp.json
```

`config/cursor/mcp.example.json` registers `yeti-footprint` and `yeti-hpc-slurm`. Reload MCP from the client. The MCP panel lists both servers. The site file in that example is this machine, Docker, and no queue. A cluster uses the [configuration](https://yeti-mcp.readthedocs.io/en/latest/configuration.html) page.

Details of the identity check are in [Installation](https://yeti-mcp.readthedocs.io/en/latest/installation.html).

### Input files

* A chromatin-accessibility file, such as BAM or single-cell fragments.
* The assay and the genome build.
* A peak file, if you already have one. Otherwise peaks can be called as part of the plan.
* A motif database, when the chosen caller uses motifs.

### How to talk to the model

In the client, say where the data are, where the job should run, and which caller you want. Read the plan and agree before any download or submission. Agreed steps then run in order: the next step starts only after the previous one has finished, and a failed step does not start the next one. The conversation after installation is in [Quick start](https://yeti-mcp.readthedocs.io/en/latest/quickstart.html). The sequence is in [Analysis](https://yeti-mcp.readthedocs.io/en/latest/analysis.html).

## Outputs

Tables and plots are written in a folder next to the run. The main result is a BED of called footprints, together with a short summary of what the score means for that caller. Motif annotation, evaluation, and enrichment tables are added when you asked for them. The file list is in [Outputs](https://yeti-mcp.readthedocs.io/en/latest/outputs.html).

## Citation

Cite this software as YETI-MCP. YETI stands for Your Expert Transcription-factor footprinting Intelligence. Use the version recorded in `RELEASE.json`.

## License

[MIT](LICENSE).
