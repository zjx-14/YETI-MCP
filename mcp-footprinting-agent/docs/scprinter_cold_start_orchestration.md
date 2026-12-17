# scPrinter cold start — MCP Footprint Agent orchestration

**Audience:** the LLM connected to the **MCP Footprint Agent** server (`python -m mcp_footprint`).

Use when MCP tools **`check_run_readiness`** / **`plan_method_config`** report incomplete **`scprinter_cache`**, or the user asks to set up scPrinter on empty storage. **Do not** copy an existing shared cache unless the user explicitly requests it.

Apptainer and **`scprinter.sif`** (cluster alias → **`scprinter_docker_cudnn.sif`**, or Docker **`yetifootprint/scprinter`**) under `execution.containers_dir` are **prerequisites**. The same image runs encode and Step 4.8 FiNeMo inside the **`scPrinter`** caller (no separate `scprinter-step48` image).

## Decision

| Situation | MCP tool |
|-----------|----------|
| Empty or missing cache; missing `.decomp` / GFF DB; many missing files | **`bootstrap_scprinter_offline_cache`** |
| Cache almost complete; only the six core basenames missing | **`ensure_scprinter_cache`** (`fetch=True`) |

Readiness `next_steps[].tool` matches this split.

## Agent sequence (mandatory order)

1. **`check_images`** (or config) — confirm `scprinter.sif` resolves under `containers_dir` (cluster alias → `scprinter_docker_cudnn.sif`). If missing, stop and tell the user to stage the SIF; do not submit bootstrap.

2. **Choose `cache` path** — group-writable directory on the execution host (e.g. under `{runs_root}/_references/scprinter_cache`). Ask if the user has no preference.

3. **`bootstrap_scprinter_offline_cache(cache=..., submit=True, ensure_image=True)`** — run on a **networked login/build** host (Slurm job inside scprinter image). Preview first with `submit=False` if the user wants to review `inner_cmd`.

4. **One status check** — after submit, `slurm_status` / job log under `{runs_root}/.../scprinter_offline_bootstrap` once; if RUNNING/PENDING, report and stop (no poll loop unless user asks).

5. **After job succeeds** — verify paths exist (or re-run **`check_run_readiness(caller='scPrinter', ...)`** with execution-host existence probe if available).

6. **`prepare_run` / submit** — only when readiness `ok` is true for scPrinter.

## Tool parameters

```text
bootstrap_scprinter_offline_cache(
  cache="{runs_root}/_references/scprinter_cache",
  submit=True,
  ensure_image=True,
  skip_download=False,   # resume: True if downloads finished, indexes pending
  skip_index=False,
  force=False,           # True only to rebuild a complete cache
)
```

## Anti-patterns

- Downloading on **compute nodes** (offline; pipeline refuses bias fetch).
- Using **`ensure_scprinter_cache`** alone for greenfield (no `.decomp` / GFF DB).
- **`run_python`** on cluster for bootstrap (use the reference Slurm job from the MCP tool).
- Assuming **`hg38_bias_v2.bw`** — benchmark uses **`hg38_bias_v2.h5`** only.

## References

- Script (also in MCP drivers): `drivers/scprinter/bootstrap_scprinter_offline_cache.sh`
- Pipeline mirror: `benchmark/pipeline/scripts/bootstrap_scprinter_offline_cache.sh`
- Detail: `benchmark/pipeline/docs/scprinter_benchmark/offline_cache_bootstrap.md`
