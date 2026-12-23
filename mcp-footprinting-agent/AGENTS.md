# MCP Footprint Agent — operator handbook

This file is the in-repo handbook for people and for a coding agent that opens
this checkout. User-facing overview: [README.md](README.md).

Per-tool usage and caveats live on that tool's MCP description (the `@mcp.tool`
docstring in `mcp_footprint/server.py`). This file does not copy them. When a
note applies to one tool, edit that description. When it applies to every
turn, edit the two runtime texts named below and keep this handbook in step.

## What the model actually sees

Three texts exist. They are not one prompt.

| Text | Who loads it | What it is |
|------|----------------|------------|
| `YETI_RUNTIME.md` | Authority. `load_system_prompt` and MCP `instructions` insert its core | Constitution. One copy |
| `mcp_footprint/client_instructions.py` | The MCP client, on initialize, if it follows the protocol | The core generated from `YETI_RUNTIME.md`, not a second copy |
| `agent/prompts/system.md` | `yeti-agent` after the core (`load_system_prompt`) | Product procedure. It does not redefine MUST rules |
| `footprint://knowledge`, `footprint://runtime`, `footprint://guide/<slug>` | On demand, when a task matches that contract | Specialty text. An unread resource is not loaded |
| This file | Nobody in the product path | This handbook |

`docs/` is classified in `mcp_footprint/operator_guide.py`. A new markdown file there fails the catalog test until it is given one role: `on_demand` (served), `human` (people only), `record` (notes, not rules), or an audit/report filename. The map for people is [`docs/README.md`](docs/README.md).

A Cursor chat that only attaches the footprint server receives the initialize
instructions plus each tool description. It does not receive `system.md` and
it does not receive this file, unless that client also reads them.
Those initialize instructions are the core of `YETI_RUNTIME.md`. They tell
every MCP host to match the user message against the knowledge index and to
read the resource named on a matched line. `yeti-agent` receives `system.md`
plus the tool descriptions, and `load_system_prompt` performs the same read.
It does not read this file.

**Reading this file at session start and putting the text into the model is
exactly prepending a requirements prompt.** A file sitting in the repo is
invisible until a loader inserts it. The product loader inserts the core of
`YETI_RUNTIME.md`, not this handbook. That earlier "do not add a loader"
sentence is superseded; the record is in `YETI_RUNTIME.md`.

Do not paste this handbook into the product prompt. Specialty contracts stay
on `footprint://knowledge` and are loaded when the task matches. One tool's
usage stays on that tool, with the shared footer generated from the constitution.

A coding agent in this workspace may still read this file because it is named
`AGENTS.md`. That session edits the repo. It is not the footprint assistant the
user talks to. `.cursor/rules/` is a separate always-on prompt for that coding
agent (official checkout, do not kill the live MCP process).

## User language

The model writes every user-facing reply in the language the user is using.
That includes progress bars, questions, option text, errors, estimates, and
summaries. Tool fields used for logs and structured values are English. Do not
paste `bars.text`, `summary`, `step_estimates.text`, or `next` unchanged.
Rewrite them in the user's language and keep the same facts: two bars, the
current step, and the remaining time for each step. A question that already
has Chinese and English versions (`question_zh` / `question_en`, `label_zh` /
`label_en`) uses the version that matches the user's language. Fields that
exist only in Chinese, such as `explanation_zh` and `judgment_zh`, are still
rewritten in the user's language. Do not omit a judgment and do not
pre-select an option.

## Official launcher and runtime authorization

Parallel worktrees are allowed. They are not the runtime.

- This repository on branch `main` is the published source.
- The official production entry is `scripts/run_yeti_mcp.sh`. Cursor and DSH `yeti-footprint` entries use `${workspaceFolder}/scripts/run_yeti_mcp.sh`. The script sets `PYTHONPATH` and `FOOTPRINT_MCP_WORKDIR`, uses the shared core runtime selected by `requirements-runtime-core.lock`, and rejects a process whose package, interpreter, lock digest, or workdir is not this checkout's authorized runtime. A project `.venv` is not required. A git worktree is not required. `--check` and `FOOTPRINT_MCP_LAUNCHER_EXEC=0` validate and do not serve.
- `python -m mcp_footprint` and `python -m mcp_footprint.server` call `authorize_process()` before `server.main()`. A rejection exits non-zero and does not start the server. `mcp-footprinting-agent/run_mcp_server.sh` and `run.sh` keep the portable defaults, then exec that same module entry, so they use this gate. They are not a second authorization policy.
- Before editing, read `git rev-parse --show-toplevel` and `git branch --show-current`. The opened folder is not automatically the process Cursor is running.
- A task branch stays in its own worktree until someone reviews the diff, runs the relevant tests, and integrates it into `main`. Do not merge every branch, and do not discard uncommitted work.
- `runtime_identity` and `runtime_pin` identify the imported source, interpreter, and pin layers. Git HEAD is diagnostic. A new commit on `main` may start. `config/runtime/integration_baseline.json` records the last explicit verification (`CODE_VERIFIED`, `PROTOCOL_VERIFIED`, `RUNTIME_VERIFIED`). Update it only with `record_baseline`. Offline tests do not mark the Cursor process verified.
- Delivered means the change is on `main` and the required runtime check has actually passed. A green test in another worktree, a commit, or an edited MCP file is not delivery by itself. Editing a tool description or this handbook does not reload the live stdio process. Restart that process from Cursor's MCP controls.
- The recommendation implementation to edit is the working copy of `mcp_footprint/preference_score.py` and `mcp_footprint/recommender.py` in this checkout. Copies in other worktrees are not a second algorithm. Do not copy an older worktree file over these two.
- A worktree with uncommitted or untracked files stays. A clean worktree whose commits are already on `main` is only a removal candidate after its path, HEAD, and empty status are recorded. Do not remove this checkout or `main`.

## Do not kill the Cursor MCP process

This section is independent of the launcher gate above. Do not remove it when changing startup.

Cursor owns the `yeti-footprint` and `yeti-hpc-slurm` stdio processes. Restart or stop them from Cursor’s MCP controls. Do not `kill`, `pkill`, or `killall` them, and do not kill a Python process because its name matches.

Before terminating any other process, record pid, command line, parent command, owner, and purpose. If any field is missing or disagrees, leave it running. `pkill -f python`, `killall python`, and `kill <pid>` without that check are prohibited.

A cleanup routine may stop only a process it started. `scripts/mcp_process_guard.py` `decide` must return `terminate` for that exact pid and command line. Preserve `python -m mcp_footprint`, `run_yeti_mcp.sh`, and a Python child of a verified Cursor `mcp-process`. A `.venv` path alone is not that process. The agent shell hook denies `kill`, `pkill`, and `killall`; `kill -0` stays allowed. The hook does not restart a server and does not retry. Do not kill the live server during a test.

## Not the pipeline TOML workflow

A **separate** Cursor skill covers the legacy HPC sample-TOML benchmark runner. That
workflow is **not** this MCP server: it does not use `plan_request` or
`prepare_run` from this MCP agent.

MCP sessions: follow **only** this file and `docs/questionnaire.md`. Do not mix in
legacy TOML runner steps unless the user explicitly changes product.

## Site config and bundled prep (do not expose to users)

- **`FOOTPRINT_MCP_CONFIG`:** shipped template is `config/site/workstation.example.yaml`.
  Real hosts use `workstation-local.yaml` (gitignored) or env vars — never cite
  `workstation-master.yaml` (removed). Missing/unreadable config **aborts startup**
  (`ConfigLoadError`); there is no silent fallback to bare defaults. **No global
  workspace binding** — tasks do not share saved config. On successful
  `prepare_run`, a per-run snapshot is written to
  `{runs_root}/runs/units/<out_name>/workspace_snapshot.json` (env, site YAML path,
  Q table). After MCP disconnect, use `read_workspace_snapshot(out_name=...)`
  and set env manually before continuing; `plan_workdir(confirm_workdir=True)` is
  per server session only.
- **`FOOTPRINT_MCP_WORKDIR`:** resolves relative `paths.runs_root` and relative
  `FOOTPRINT_MCP_CONFIG` (defaults to process cwd).
- **Workdir-only layout:** set `FOOTPRINT_MCP_RUNS_ROOT` to the workspace root. Defaults
  under it: `config/`, `resources/`, `methods/drivers/`, `methods/pipeline/`,
  `runs/units/<out_name>/`, `runs/pipeline/`. Do not cite paths outside the workdir
  (no sibling `benchmark_pipeline` on shared filesystems). In-container pipeline bind
  stays `/benchmark_pipeline` (not a host folder name).
- **Bundled prep snapshot:** the in-repo snapshot is a sync source only.
  On the host, the staged copy is `{runs_root}/methods/pipeline`.

## Runtime contract

These rules are already in `agent/prompts/system.md` and, in short form, in
`client_instructions.py`. This section is the handbook copy. If they diverge,
the runtime texts and the tool descriptions win for a live session; update this
section in the same change.

- Do not invent a path, a genome, a caller, or a tool argument. Do not ask the user to name a script or a tool.
- Ask one specific question when a required value is still missing before a plan exists, then stop. The plan sign-off is different. After the user names a method, show the complete unconfirmed plan, including the time reference, the Q question table, and the E question table, demo or not, then stop so the user can confirm execution or request a change. Do not confirm the run in the turn that only names the method. After a tool returns, including when its error names a parameter, report that result. Do not ask as though the call never happened.
- A genome build is not final until the user confirms that Q-table row, including a build they typed and a build inferred from a file. Do not pass an unconfirmed build to a genome-dependent tool, and do not take hg38 from the site file, from a path, or from an example.
- If the user did not supply BAM, peaks, or fragments, ask where the data comes from before `plan_request`. Do not fill `data_source` from the site file or from `benchmark_template`.
- Library depth is measured from the files. Do not ask for it. Pass `n_reads`, `n_fragments`, or `n_barcodes` only when the user stated that parameter, a later answer assigns it, or a tool measured it.
- At session start call `context_resolve(action='new_task')`. Pass the returned `context_handle` on every later footprint tool call. The server does not keep the plan, the host, or the handle after the call returns. Pass `request_plan` and `execution` on later calls.
- Show motif-agnostic and motif-informed callers as two lists. Do not merge or re-rank them. The user picks one name. Each list is the published cohort: 8 motif-agnostic and 7 motif-informed. The percentile uses every member. A missing accuracy, robustness, time, or memory value is the worst value in that component. Do not drop a caller because it needs a GPU, because GPU was not confirmed, or because a fitted curve is missing. The counts stay 8 and 7 unless the user asks to add a method to comparison and recommendation. Detail is in [`docs/questionnaire.md`](docs/questionnaire.md) under Recommendation scoring. `PRINT`, `seq2PRINT`, and `scPrinter` are the registry id `scPrinter`. The everyday method name is `RGT-HINT`. `HINT` is the registry id and an accepted alias of `RGT-HINT`. TraceBIND in this registry is the CPU caller.
- One plan sign-off, after the plan is visible. Naming a caller does not confirm the run. Call `plan_request` with `confirm` omitted or false and show `what_this_run_is.markdown_table` every time, demo or not. The title is What this run is. Keep every row. Then show `downloads_and_prep.markdown_table`, the method, parameters, path, `setup_steps`, method settings, scope fields, `step_schedule.markdown_table`, and `estimate_table.markdown_table`. Environment installation and configuration and preprocessing are two different major steps. The step schedule lists only steps that will run. A step that is already finished or will be skipped is not listed. In that same turn, demo or not, the plan is complete only with the Q question table (Table A, `Q1`–`Q21`, every parameter row, including a row that was not asked and the reason) and the E question table (Table B, every E row, or an empty table). A demo with a published configuration fills those rows from that configuration and does not omit either table. Then stop. The user decides whether to confirm execution or to change the plan. A requested change is not confirmation: show the complete plan again, including both tables. That one agreement covers creating directories, pulling images, installing the environment, downloading reference data and any other download besides the earlier demo-input download, and submitting the job. Pass the matching `confirm_*=True` from that agreement. Do not ask those as separate questions, and do not ask them again. Do not pass `skip_*`. When the user says they do not need one item, pass that gate in `waived_gates` on the call that should skip it. `confirmation_policy()` does not store the waiver.
- Before the complete plan is shown, do not ask the user to confirm any workflow run. The only earlier confirmation is permission to download missing demo inputs. Download those first, then judge callers and time estimates, then show the plan. That download does not confirm the plan. Named inputs that are not the demo, reference downloads, image pulls, directory creation, setup, and job submission wait for the plan.
- An independent scientific tool can be called on its own after its own confirmation. It does not need a frozen workflow plan. After the user confirms a full plan and the execution table, hand off once: `plan_autonomous_workflow(confirm_autonomous_config=True)` then `run_autonomous_workflow(confirm_autopilot=True)`. Do not call `prepare_run`, `submit_job`, `run_downstream`, `run_peak_calling`, `run_scatac_pseudobulk`, `benchmark_caller`, `collect_results`, `analyze_footprints`, or `summarize_run` to execute, retry, or switch a phase of that confirmed workflow. Do not ask whether to continue between phases. For status, show the two bars and the paths the handoff returned. Do not search the output directory.
- Formal execution requires a frozen plan: `workflow` schema `workflow-plan-1` with `workflow.frozen`. One user request is one task. A change of goal or stages is a new plan revision, not a new task. An artifact becomes READY only when that plan, step, and unit accept it. A file on disk is not READY by itself. `BLOCKED` and `UNKNOWN` are not resubmitted. `figures` is optional and does not block `report`. `genetic` stays blocked until the motif scored output for that unit is READY. A job with no `workflow` field is legacy and is not this path. Detail: [`reports/WORKFLOW_PLAN_CONTRACT_20261215.md`](../reports/WORKFLOW_PLAN_CONTRACT_20261215.md).
- A real `sbatch` runs after the tool's own confirmation. There is no `ALLOW_SUBMIT` process switch. When a tool returns `ok: false` or `blocked: true` for a technical or policy error, report the reason. Do not retry the submission with different parameters.
- `job_health` or `monitor_remote_slurm_job` reports an existing job. Do not wait for the job inside one call, and do not use either tool to start another workflow.
- During a long tool call the product agent may emit a heartbeat every 15 seconds. Waive `record` or `heartbeat` only when the user says they do not need that one. Do not write `config/agent_session.json` or `config/confirmation_policy.json`.

### Question ledger (report every question as two tables)

The canonical question numbers used by these gates (`Q2` assay, `Q5b` scATAC
barcode/annotation, `Q9b` genomic range, `Q10b` evaluate metric, …) are **stable** —
never renumber them. Report the Q table when it is filled, and again at confirm
time, before any `prepare_run` or `submit_job`. `record_agent_session` returns
both tables; show both. Do not create a server-side Q-table draft or restore one
into a new session. User paths and parameters go on `plan_request`.

Never show only Table B. Table A is what makes the Q table auditable, and its
`not asked` cells are the evidence a skipped question was skipped on purpose.

| Table | Contents |
|-------|----------|
| **A — canonical (`Q1`–`Q21`)** | Every row of `mcp_footprint/question_ledger.py` `TABLE_A_ROWS`, in that order: `Q \| topic \| what it asks \| this session's value \| how it was resolved`. Include slots that were **not** asked, marked `not asked` / `n/a` with the reason (e.g. `waived`, `evaluate off`, `not a GWAS goal`). `Q5b` / `Q5c` are part of `Q5`, `Q9b` is part of `Q9`, and `Q10b` is part of `Q10`. Operational approvals (downloads / staging / image pull) are listed per run but carry no `Q` number. |
| **B — session extras (`E1`, `E2`, …)** | Questions this run's data forced that `Q1`–`Q21` do not cover, numbered in the order actually asked. `E*` numbers are per session. Do not copy labels from example write-ups. |

Full `Q1`–`Q21` enumeration lives in [`docs/questionnaire.md`](docs/questionnaire.md).
This section is the single definition of the Q table.
[`docs/confirmation_defaults.md`](docs/confirmation_defaults.md) only points here.
New questions are appended (`Q21`, …). The original twenty slots `Q1`–`Q20` are
never renumbered. `Q21` is the phenotype table and must be confirmed before a
GWAS goal.

Do not write a shared session archive. Execution logs go to
`{runs_root}/_workspace/logs` on the execution host once the work directory is
known (`YETI_EXEC_LOG_DIR` overrides that directory and cannot point inside this
checkout). Before a work directory exists they go to `~/.cache/yeti-mcp/logs`.
The server assigns `task-<uuid>` when Cursor calls without `YETI_EXEC_TASK_ID`.
That id is an execution-log id, not a Slurm job id. A session archive is written
only as `{run_dir}/mcp_session_record.json` when the caller names `run_dir`.
When a config file has to be written, it is created outside the checkout as
`{runs_root}/config/yeti-config-<timestamp>-<id>.yaml` on the execution host.
Pass that returned path as `execution.config_file`. Do not edit `config/config.yaml`.

After each user reply, before the next question or the next tool that uses
that reply, call `record_dialogue` with the assistant text just shown and the
user reply unchanged. A fixed-choice slot also passes `slot` and
`selected_id`. The server stores that slot's full option list with the reply.
This call does not read the host chat.

When the workflow is finished, or the user ends the session, call
`summarize_run` and then `record_agent_session` as those tools describe.
`summarize_run` is the summary writer. It is not how a phase is executed; the
handoff above owns execution. Call `summarize_run` when the user asks for the
written summary or the run has already finished.

## Tool index

Usage, arguments, and caveats are the tool description. This index only says
which tool owns the topic.

| Topic | Tool whose description is the usage |
|-------|--------------------------------------|
| Demo and every other request | `plan_request` |
| Caller ranking | `recommend_caller` |
| Where the job runs | `use_execution_host` |
| Session identity | `context_resolve` |
| Q tables at the end | `record_agent_session` |
| Peak accession and caller preview | `prepare_run` (not the phase executor after handoff) |
| One BED × one trait LDSC, shared munge | `run_ldsc` |
| Two progress bars | `workflow_health`, `demo_download_health`, `job_health` |
| scPrinter empty cache vs six-file top-up | `bootstrap_scprinter_offline_cache`, `ensure_scprinter_cache` |
| RGT-HINT rgtdata, PeakSeq mapdir, FIMO, TF list | `ensure_hint_rgtdata`, `build_peakseq_mapdir`, `ensure_fimo`, `ensure_cell_tf_list` |
| Evaluate ground truth, FIMO cache, references | `plan_evaluate_ground_truth`, `plan_fimo_cache_staging`, `ensure_references` |
| Images and host runtime | `plan_container_images`, `plan_setup_environment`, `pull_container_images`, `install_remote_apptainer` |
| Figures | `plan_figure_route`, `plot_data`, `plot_benchmark`, `plot_length_ridges`, `plot_method_overview`, `plot_accuracy_robustness_scalability`, `plot_gwas_enrichment` |
| Written summary | `summarize_run` |

Operator notes that are not one tool:

- Prep stage order matches the shipped reference chain. See [`docs/prep_parity_contract.md`](docs/prep_parity_contract.md) and [`docs/mcp_prep.md`](docs/mcp_prep.md). Do not suggest legacy prep staging unless the user opted in ([`docs/legacy_prep.md`](docs/legacy_prep.md)).
- Unattended runs resolve every Q slot before `plan_autonomous_workflow`. The supervisor uses `frozen_config` only. See [`docs/autonomous_workflow.md`](docs/autonomous_workflow.md).
- Container runtime is opt-in. `config/config.yaml` ships an empty `container_runtime`. Apptainer is used only when that field, or `FOOTPRINT_MCP_CONTAINER_RUNTIME`, is `apptainer`. Docker is `FOOTPRINT_MCP_CONTAINER_RUNTIME=docker`. SSH and Slurm do not select either. Apptainer's install prefix is `$HOME/.local/apptainer/`, never `runs_root`.
- `strategy` does not select the caller and does not measure image downloads. After the user names one caller, `plan_request` times every image that caller will pull. The full pull waits for `plan_request(confirm=True)` and runs inside `run_setup_environment`. That step note is [`docs/image_pull_timing.md`](docs/image_pull_timing.md), loaded as `footprint://guide/image-pull-timing` when the user message matches the `image-pull-timing` index route. The same caveats are on those three tools.
- The driver catalog is `plan_figure_route(list_group=…)`. Do not write a plotting script in the session.
- Managed downloads verify md5 and sha256 when the config declares them. A missing pair returns `checksum_warning`. Sidecars written by `verify_benchmark_download(record_checksums=True)` or a local-archive install are the baseline and are not overwritten; a later mismatch is `checksum_changed`, a warning rather than a hard block.
- User-added callers go through `validate_custom_method` then `register_custom_method(confirm=True)`. They are not auto-recommended unless `recommend_caller(include_custom=True)`.

Gates and defaults: [`docs/confirmation_defaults.md`](docs/confirmation_defaults.md).
Readiness: [`docs/readiness.md`](docs/readiness.md).
scPrinter cold start procedure for operators: [`docs/scprinter_cold_start_orchestration.md`](docs/scprinter_cold_start_orchestration.md).
The tool descriptions are the copy the product model sees.
