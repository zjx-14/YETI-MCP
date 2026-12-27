# Interaction record

Each task writes a Markdown file while the conversation proceeds. A call is appended when that call returns. The section holds the arguments that were sent and the result that came back. The sentences you typed in the client are not copied into the file.

The id in the file name is the execution-log id. It is not a Slurm job id. A job id returned by a call stays inside that call's result.

## Where the files are

Once a work directory is confirmed, a local run writes under `{work directory}/_workspace/logs`. Before that directory exists, the files are under `~/.cache/yeti-mcp/logs`. On a cluster, this machine keeps a copy in that cache, and the same records are written under `_workspace/logs` on the execution host.

| File | What it holds |
| --- | --- |
| `task-<id>.md` | The readable record. Objective, scope, and constraints come first. Then one section per call. |
| `task-<id>.detail.jsonl` | The same calls, one JSON object each, written at the same time |
| `task-<id>.config.jsonl` | The server, execution, reference, plan, and method settings in force for that call |

A sibling `.server.json` stores write counts only. It has no arguments and no results.

A key whose name contains password, secret, token, or api_key is stored as `<redacted>`. The record leaves out a message the client blocked before sending, and it leaves out the HPC server's own tool internals.

## Several turns

The replies below show the shape of what the model returns. They are not a scored ranking. Ranks, preference scores, wall times, and peak memory depend on the assay, the library, and the objective, so this page does not print them. The finished bulk demo on {doc}`demo` is the ranking and the files from one real task.

:::{container} yeti-msg yeti-user
<p class="yeti-who">User · 1</p>

Recommend a caller for this demo.
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">Agent · 1</p>

The plan is not confirmed, and nothing has been downloaded or submitted. Two lists come back, scored apart. One is motif-agnostic. The other is motif-informed. A leader on one list is not a rank on the other. Each row has a rank, a caller name, a preference score, Integrated Score, an estimated wall time, and an estimated peak memory. Integrated Score is shown and is not a term in the score. A missing number stays on its list. Pick one name from one list, and name the partition and the absolute work directory.
:::

:::{container} yeti-msg yeti-user
<p class="yeti-who">User · 2</p>

Use one caller from the list. Partition {slurm partition}, work directory {your work directory}.
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">Agent · 2</p>

The reply restates the caller, the assay, where the job will run, and the work directory. It shows what is already on disk and which preparation is still needed, then a step list with an estimated time on each row. Setup does not start until you agree to that plan.
:::

:::{container} yeti-msg yeti-user
<p class="yeti-who">User · 3</p>

Yes, I confirm this plan.
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">Agent · 3</p>

Agreement is what allows the setup steps, then preparation, then submission. After a job finishes, the model reads the collected BED and the summary and tells you the interval count, the score meaning, and which files were written. Those numbers for one finished run are on {doc}`demo`.
:::

:::{container} yeti-msg yeti-user
<p class="yeti-who">User · 4</p>

Show me the report.
:::

:::{container} yeti-msg yeti-agent
<p class="yeti-who">Agent · 4</p>

The reply returns the HTML report for that run. The panels in it are drawn from the footprint BED and the motif overlap table. The report from the finished bulk demo is on {doc}`demo`.
:::

## Closing a record

Ask to archive the conversation when the run is finished. The server shows the question table first. After you agree, it writes `mcp_session_record.json` in the run directory you named. That file holds the question table, the confirmations, the tool trace, and the plan. It is written on the execution host, and it is not reused as the next conversation's configuration.

The finished bulk demo, including its files, is in {doc}`demo`.
