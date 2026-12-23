# YETI-MCP minimal demo

v2 is the full-chr19 quick start. v1 is a 600 kb window smoke package on the same chromosome. It remains under `dist/`, and the current install does not use it.

The demo starts the existing MCP server, lets `recommend_caller` choose the caller, and confirms the environment steps in `plan_request`. Autopilot runs the analysis stages, timing, figures, and report. It does not change the production config, the recommendation table, or TOBIAS parameters. The result is not a whole-genome benchmark.

`demo.yaml` uses the same execution switches as `config/config.yaml`. When unset, `mode` is `local`, `ssh_host` is empty, and `scheduler` is `none`. Extra demo defaults are Apptainer, the image directory, the image mirror, the run directory, and the Mini Reference path. Override them at runtime with `FOOTPRINT_MCP_MODE`, `FOOTPRINT_MCP_SSH_HOST`, and `FOOTPRINT_MCP_SCHEDULER`, the same as the main server. The host name is passed for this run and is not written into the config. `scripts/sync_mcp_tree.sh` checks the code tree on that host before SSH execution. `YETI_DEMO_SSH` and `YETI_DEMO_DIR` override only the sync target. A workstation copy whose `mcp_source_stamp` was overwritten refuses to start from its own launcher when the digest does not match.

## Requirements

- Linux x86_64
- Apptainer installed (on `PATH` or at `~/.local/bin/apptainer`)
- About 16 GiB of memory, 25 GiB of free disk, and outbound network access
- Python 3.10+ (`setup_demo.sh` creates a virtual environment used only by the demo)

Caller software, a reference genome, example data, and Slurm do not need to be prepared in advance.

## Run

From this directory:

```bash
./setup_demo.sh
./run_peer.sh          # interactive: pick one of the six peers (recommended)
# or skip the menu with an argument:
./run_demo.sh motif-agnostic
```

The six paths are peers. They do not depend on each other. Running only one of them is valid. Each passes `goal=balanced` (accuracy 0.60, robustness 0.20, time 0.10, memory 0.10). The two motif groups are always scored separately. For ATAC-seq, agnostic is **DNase2TF** and informed is **TOBIAS**. For scATAC, agnostic is **DNase2TF** and informed is **TOBIAS**.

| Peer | Command |
|------|---------|
| Bulk motif-agnostic | `./run_demo.sh motif-agnostic` |
| Bulk motif-informed | `./run_demo.sh motif-informed` |
| scATAC motif-agnostic | `./run_singlecell.sh scatac motif-agnostic` |
| scATAC motif-informed | `./run_singlecell.sh scatac motif-informed` |
| BMMC motif-agnostic | `./run_singlecell.sh bmmc motif-agnostic` |
| BMMC motif-informed | `./run_singlecell.sh bmmc motif-informed` |

When the peer, dataset, or strategy is not named, a terminal asks one item at a time. For a non-TTY or a batch run, pass the arguments, or set `YETI_DEMO_PEER` and `YETI_DEMO_ACCEPT_PEER=1` (`run_demos_matrix.sh` already passes explicit arguments for each peer). `./run_demo.sh` asks only the bulk strategy. `./run_singlecell.sh` can ask for the dataset and the strategy. `./run_peer.sh` covers all six in one menu. RGT-HINT needs `ensure_hint_rgtdata` to download a genome for the organism. Footprints still use only the chr19 BAM and peaks.

Running both strategies for one dataset in one process (`both`) is still supported. With `--continue-on-error`, a failure of the first does not block the second (useful for diagnosis):

```bash
./run_singlecell.sh scatac both --continue-on-error
```

Run all six peers (sequential by default; one failure does not stop the rest; parallel is optional):

```bash
./scripts/run_demos_matrix.sh
./scripts/run_demos_matrix.sh --parallel   # when resources allow; five MCP and Apptainer processes start together
```

Each peer's job directory is `output/peers/<peer>/` (its own `runs_root`, summary, and `tool_trace.json`). Images, the reference, and unpacked data stay in `images/`, `reference/`, and `data/`, shared read-only.

Clear the runs and test again (images and the unpacked reference stay):

```bash
./scripts/reset_demo_env.sh
./scripts/run_demos_matrix.sh
```

Also delete data, the reference, and images, then install from the start:

```bash
./scripts/reset_demo_env.sh --full
./setup_demo.sh
./scripts/run_demos_matrix.sh
```

During a demo, open that peer's `output/peers/<peer>/tool_trace.json`. `logs/run_tool_trace.json` keeps only the latest bulk run. Do not treat it as the current peer's trace.

`setup_demo.sh` can be run again. An unpacked Mini Reference and example data are reused. It does not choose a caller and does not download caller images.

## What gets downloaded

`setup_demo.sh` installs only the Mini Reference and example data below. Caller images are pulled by the setup steps of that `plan_request`. The summary is in that run's tool trace. The install does not download a full hg38, and it does not slice chromosomes or rebuild indexes on the user's machine.

| File | Version | Bytes | SHA256 |
|---|---|---:|---|
| `yeti-mini-reference-v2.tar.gz` | v2 | 16,985,441 | `683ba736bc96f0b3945d65569cb54ed061d4e1b7f85b758f7a269a0018794181` |
| `yeti-demo-dataset-v2.tar.gz` | v2 | 121,111,156 | `65d2062efd2c546ce231f40990a44834517fe89edcec9a3746e94f4bd027509a` |
| `yeti-mini-reference-v1.tar.gz` | v1, not installed | 356,434 | `b853dff576729d50aae15b1f5973fc697ea40f6072f9b8e695b9f04ba2be255f` |
| `yeti-demo-dataset-v1.tar.gz` | v1, not installed | 2,934,029 | `2d843b9c2c899394e486b345e68b2d7a30c1c86f7ce567ebf596d6de4ad80b2f` |

The v2 reference is the full UCSC hg38 / GRCh38 chr19, length 58,617,616, chromosome name `chr19`. The dataset is the chr19 alignment of ENCODE GM12878 ATAC-seq (ENCSR095QNB, GEO GSE170245) ENCFF415FEC, and the chr19 peaks from ENCFF346CZA. Motifs are the original 12 JASPAR 2026 CORE entries.

The public record is [10.5281/zenodo.24452059](https://zenodo.org/records/24452059). Anonymous download URLs:

```text
https://zenodo.org/records/24452059/files/yeti-mini-reference-v2.tar.gz?download=1
https://zenodo.org/records/24452059/files/yeti-demo-dataset-v2.tar.gz?download=1
```

`setup_demo.sh` checks the SHA256 before it unpacks. An HTML login page stops the install. It does not fall back to `dist/` in the repository.

Developers diagnosing an archive that is already checksummed can set `YETI_DEMO_ALLOW_LOCAL_ARCHIVE=1`. The log says that is not an anonymous download. Do not treat it as a release install.

`scripts/build_mini_resources.py` builds these packages on a development machine. A user install does not run it.

## MCP flow

`config/request.txt` is the fixed description of this chr19 ATAC-seq analysis. `run_demo.sh` starts `python -m mcp_footprint` through `agent/yeti_mcp/McpClient`. Both paths use `goal=balanced` and pass `strategy`. The caller comes from that `recommend_caller`. The recorded motif-agnostic value is DNase2TF. The recorded motif-informed value is TOBIAS. If the bulk recommendation does not match that record, the script stops and does not switch callers. The confirmed `plan_request.setup_steps` decide the environment steps. Images, the reference, DNase2TF `build_peakseq_mapdir`, and RGT-HINT `ensure_hint_rgtdata` run only when the plan lists them.

`plan_workdir` matches production MCP: it shows `runs_root` first, and sets `confirm_workdir=True` only after the terminal enters `y` or `yes`. Unattended batches (`run_demos_matrix.sh`) default to `YETI_DEMO_ACCEPT_WORKDIR=1`. A single run can set that variable or pass `--accept-workdir`.

One workstation run already checked the full chr19 reference, the chr19 BAM, and the chr19 peaks. TOBIAS finished ATACorrect, footprinting, and BINDetect. The current driver collects only the bound BED. That `footprints.bed` had 1314 rows, all on chr19 and within 58,617,616. 1314 is the result of that input and those parameters. It is not a target to match.

## Results

When the demo finishes it prints `output/peers/<peer>/presenter_handoff.txt`. The Markdown and HTML paths inside it are `RUN_REPORT.md` and `RUN_REPORT.html` returned by Autopilot. The scientific result is `results_summary/SUMMARY.md` in that unit's record. Bulk peers are `bulk_motif_agnostic` or `bulk_motif_informed`. The single-cell index lists only those returned paths. BMMC Ery, Mono, and HSC are each one unit. prep_chain receives only that unit's `cell_types`.

The trace is still `output/peers/<peer>/tool_trace.json`. It records the recommendation and install steps. It does not own stage timing or figures.

## Time and memory

Use Run elapsed in the Autopilot `RUN_REPORT`, and elapsed on each unit, as the time for this run. Parent elapsed is not the sum of the units. Wall time and memory from the recommendation are estimates, not the measured time of this run. Image download and install time are in the peer's `tool_trace.json`. Do not add them to this analysis elapsed time.

An earlier workstation diagnosis timed the image download together with one analysis. Those numbers are not the current live execution. Do not cite them in a demo.

## These results are not a benchmark

Bias correction and background estimation finish on chr19 only, not on the whole genome. Twelve motifs are not the full library. Do not use these numbers to change production ranks. Production still uses the full reference.

## Troubleshooting

- Network or a login page: when the log says `returned an HTML login page`, the URL did not provide the archive. Do not ignore that error and unpack.
- Checksum failure: setup stops when the SHA256 does not match the table, and it keeps the unfinished `.partial`. An HTML response is deleted.
- Apptainer: install Apptainer when the executable is missing. A failed image check does not switch to another version.
- Access: both packages download from a public Zenodo record and do not need a GitLab login. The repository itself stays private.
