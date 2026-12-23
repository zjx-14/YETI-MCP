# Prep chain stage order (MCP ≡ reference)

The reference matrix runs **`run_prep_chain`** before the caller phase. MCP uses the
**same** ordering and downsample units via `plan_prep_chain` / `run_prep` / catalog
`run_benchmark_preprocess` — see [`prep_parity_contract.md`](prep_parity_contract.md).

**Authority (shipped in this repo):** vendor snapshot
`pipelines/benchmark_prep_chain.py` + `benchmark_assay_router.py` (`prep_steps`,
`downsample_unit`). MCP does **not** auto-run inside `prepare_run`; submit each stage
(or `run_benchmark_preprocess` for catalog fixtures).

**Discovery:** call MCP tool **`plan_prep_chain`** (same logic is attached to **`prepare_run`** as `prep_chain_plan`).

**Catalog datasets:** **`plan_benchmark_preprocess(dataset, save_plan=True)`** builds the **full** `execution.roadmap` and writes under the prep run dir: `benchmark_preprocess_plan.json`, `benchmark_preprocess_state.json`, `preprocess_progress.json`, and `checkpoints/` (same idea as `{runs_root}/_setup/checkpoints/` for environment setup). Poll **`preprocess_health()`** for bars. Then **`run_benchmark_preprocess`** one step at a time until `execution.prep_complete`, then `prepare_run_handoff`. Use `replan=True` only to replace the saved plan.

---

## scATAC (main matrix)

| Order | Pipeline (`prep_steps` + manifest) | MCP tool / stage |
|------:|-------------------------------------|------------------|
| 1 | `scatac_pseudobulk` — `run_scatac_pseudobulk.py --library` [`--paired-bam` if `paired_scatac`] | `run_prep(stage='scatac_pseudobulk', …)` — benchmark uses **`mode=library`**, `call_peaks=1` optional |
| 2 | Cell **downsample** when unit `pct < 100` (`downsample_unit=cell`; may rebuild pseudo-bulk under `work_dir/prep`) | `run_prep(stage='downsample', pct=…, seed=…)` on library BAM |
| 3 | Peaks from sample TOML or MACS2 | User `peaks=` or `run_peak_calling` |
| 4 | Write `prep/input.json` (`bam`, `peaks`, `hint_sample=…_lib_…`) | — |
| 5 | Caller (RGT-HINT, Wellington, …) | `prepare_run` → `submit_job` (`assay='scATAC'`, BAM = pseudo_bulk) |
| 6 | Motif + evaluate | `run_downstream` (`motif` or `motif_import`) → `evaluate` [→ `mpbs_peak`] |

**Inputs:** `fragments.tsv.gz` (+ barcodes for library mode), not a pseudo-bulk BAM yet.

**Shift gate:** scATAC uses Tn5; run `plan_cut_shift` before `prepare_run` (Cell Ranger +4/−5 → `pre_shifted='4/-5'` or confirm default).

---

## Deaminase → pseudo-cutsite (every caller except ACCESS-ATAC)

The usual new input is a deaminased BAM. A FASTQ pair is aligned first. An aligned BAM skips alignment. Every caller except ACCESS-ATAC then runs pseudo-cutsite on that BAM before calling. scPrinter is in that set. ACCESS-ATAC reads the deaminased BAM and does not run pseudo-cutsite.

Time for a new library uses its read count against the methods-section totals, K562 105000000 and GM12878 250000000. That estimate is available before pseudo-cutsite runs. The caller job for a cut-site method still waits for the pseudo-cutsite BAM.

Benchmark units like `K562_deaminase_pseudocutsite_expanded` are still the deaminase assay. The `prepare_run` token **`pseudo-cutsite`** names the adapted BAM (site downsample). It is not a second assay. ACCESS-ATAC deaminase resource curves use the original deaminase sample, not that expanded BAM. scPrinter deaminase rows stay on the expanded pseudo-cutsite sample and enter the deaminase fitted curve. ChromBPNet is fitted on DNase-seq, ATAC-seq, and scATAC.

| Order | Pipeline | MCP |
|------:|----------|-----|
| 1 | `deaminase_prep` (only when sample is `deaminase_raw` / FASTQ) | `run_prep(stage='deaminase_prep', fastq_r1/r2, bwa_index=…)` |
| 2 | `deaminase_pseudocutsite` — shared under `output_root/deaminase_pseudocutsite/<source>/` (MACS2 → `peaks.narrowPeak`; pipeline also mirrors `peaks.natural.narrowPeak` for legacy benchmark TOMLs) | `run_prep(stage='pseudocutsite', bam=filtered.bam, peaks=…)` — peaks are **inputs**; MCP uses `peaks.narrowPeak` only (no `peaks.natural` name) |
| 3 | Downsample — **read** (bulk pseudo-cutsite) or **site** (`*_pseudocutsite_expanded`) | `run_prep(stage='downsample', …)` |
| 4 | Peaks filter (`prepare_peaks_for_rgt`) | User peaks or `run_peak_calling` |
| 5 | `prep/input.json` | — |
| 6 | Caller | `prepare_run(bam=pseudo_cutsite.bam, assay='pseudo-cutsite' or 'deaminase', …)` |
| 7 | Motif + evaluate | `run_downstream` |

**Do not** run `pseudocutsite` before **ACCESS-ATAC** (that caller reads raw deaminase edit signal).

---

## Deaminase raw (ACCESS-ATAC only)

| Order | Pipeline | MCP |
|------:|----------|-----|
| 1 | `deaminase_prep` if FASTQ | `run_prep(deaminase_prep)` |
| 2 | No pseudocutsite; **MACS2 on deaminase BAM** (manifest omits peaks) | `run_peak_calling` after user confirms `peaks_source=macs2`, then `prepare_run(ACCESS-ATAC, peaks=…)` |
| 3 | Caller + downstream | as above |

---

## DNase / ATAC bulk

Pipeline `prep_steps=()` — only optional **read** downsample + peaks from TOML:

1. `run_prep(downsample)` if `pct < 100`
2. `peaks` from TOML or `run_peak_calling`
3. `prepare_run` → caller → motif → evaluate

---

## After prep (all assays)

Same as every `run_*_benchmark.py` **post-prep** unit:

1. **Caller** — registry `commands` in `tools.yaml`
2. **Motif** — `motif` (FIMO∩) or **`motif_import`** (TOBIAS, PIQ, CENTIPEDE, msCentipede, BinDNase)
3. **Evaluate** — `footprints_scored.bed` + ChIP + TF list
4. **Optional** — `mpbs_peak`, LDSC, g-chromVAR (pipeline flags; MCP `run_downstream`)

`benchmark_caller` on a resolved dataset runs **caller → motif → evaluate** in one Slurm job; it does **not** run scATAC/deaminase prep — the dataset BAM must already match the pipeline manifest.

---

## MCP stage registry

| MCP `run_prep` stage | Pipeline step id |
|----------------------|------------------|
| `deaminase_prep` | `deaminase_prep` |
| `pseudocutsite` | `deaminase_pseudocutsite` |
| `scatac_pseudobulk` | `scatac_pseudobulk` |
| `downsample` | `downsampling` |
| `peaks` | MACS2 + filter (also `run_peak_calling` tool) |

See `registry/analyses.yaml` and `drivers/README.md` (Upstream prep stages).
