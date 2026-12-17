# drivers/ — per-tool driver code (lives in the repo, not the image)

Your container images are **environment-only** (interpreters + libraries), and you
don't want to change them. So the *driver* code — the glue that turns a tool's
library into `footprints.bed` for a given BAM — lives **here**, in this repo, and is
bind-mounted into the container at run time.

## How it works

At run time the MCP bind-mounts:

1. **This directory** (read-only) at `execution.drivers_mount` (default `/opt/mcp_drivers`)
2. **`paths.pipeline_repo`** (read-only) at `/benchmark_pipeline` — the full HPC
   `benchmark/pipeline` tree; see [`docs/pipeline_vendor_parity.md`](../docs/pipeline_vendor_parity.md)

Command templates in `registry/tools.yaml` / `registry/analyses.yaml` reference drivers via `{drivers}`:

```yaml
commands:
  - "Rscript {drivers}/dnase2tf/run.R --bam {bam} --peaks {peaks} --outdir {outdir}"
```

renders to:

```
apptainer exec --bind /host/mcp_drivers:/opt/mcp_drivers:ro dnase2tf.sif \
  bash -lc 'Rscript /opt/mcp_drivers/dnase2tf/run.R --bam ... --outdir ...'
```

So the image supplies R + the DNase2TF library; **this repo supplies `run.R`.** Edit a
driver → `sync_drivers` → resubmit. No image rebuild, ever.

## What's ported (command_status: ported)

Faithfully copied/adapted from the validated HPC pipeline, restructured to run
inside the image as one entrypoint:

| Tool | Driver | Source ported |
|------|--------|---------------|
| PIQ | `piq/run_piq.sh` + `common.hg38.r` | pipeline.py (bam2rdata→pwmmatch→pertf) + piq_bed.py |
| HINT (incl. **hint-atac**) | `hint/run_hint.sh` + `run_rgtdata_bootstrap.sh` | hint/pipeline.py (dnase/bc/atac) + step2 rgtdata bootstrap (`ensure_hint_rgtdata`; genome fetch needs network / must-prestage) |
| Wellington | `wellington/run_wellington.sh` | wellington/pipeline.py + wellington_bed.py |
| BinDNase | `bindnase/run_bindnase.sh` + `prepare_bindnase_data.py` + `bindnase_driver.R` + `bindnase_join.py` | in_container scripts (verbatim) + run_bindnase.py join |
| TOBIAS | `tobias/run_tobias.sh` + `json_to_yaml.py` + `wilson.snake` | tobias/pipeline.py (in-image TOBIAS_snakemake → bound BED) + tobias_bed.py |
| ACCESS-ATAC | `access_atac/run_access_atac.sh` | access_atac/pipeline.py + **bind** `pipelines/access_atac/vendor` → `/access_atac/vendor` (parity with HPC pipeline; see `tools.yaml` binds) + access_atac_bed.py |
| CENTIPEDE | `centipede/run_centipede.sh` + `centipede_cli.R` + `centipede_sites_to_bed.py` | centipede/pipeline.py (getfasta→FIMO→R) + centipede_bed.py |
| Neph (fp2012) | `neph/run_neph.sh` + `neph_merge_bed.py` | neph/pipeline.py (bamtobed→bedops cleavage→fp2012) + neph_bed.py (score=−FOS) |
| msCentipede (plain) | `mscentipede/run_mscentipede.sh` + `fimo_to_mscentipede_motifs_py2.py` + `mscentipede_posterior_to_bed.py` | mscentipede_learn_infer.py PLAIN model (py2 call_binding learn/infer) + mscentipede_bed.py (LogPosOdds→prob). flexbg intentionally skipped. Benchmark EM cap: `max_iter=100` via method_config → `--maxiter` + `container_maxiter` image; see `docs/mscentipede_benchmark_parity.md`. |
| MILLIPEDE | `millipede/run_millipede_prep.sh` + `run_millipede_model.sh` + `prepare_millipede_data.py` + `millipede_driver.R` (verbatim) + `millipede_join.py` | Two-container (prep=biotools, model=millipede via the image's `millipede` wrapper, bin M5) + run_millipede.py join. **Distinct method from BinDNase.** Smoke-tested green end-to-end. |
| FLR | `flr/run_flr_prep.sh` + `flr_prep_cli.py` + `flr_one_motif.py` + `run_env.py` + `flr_mixture_fit.R` + `MixtureModel.r` (verbatim) + `flr_scores_to_bed.py` | Per-motif multinomial mixture. Two-container (prep=biotools/pysam+numpy, fit=flr/R) + _combine_flr_scores (score=llr). Prep live-tested in biotools; fit needs the flr image. |
| footprint_tools | `footprint_tools/run_ft_{prep,calls,tabix,posterior,merge}.sh` + `ftd_launcher.py` (verbatim) | 5-step alternating chain: prep+tabix+merge in biotools, ftd learn_dm→detect→learn_beta→posterior in the footprint_tools image. Precomputed in-image bias model; canonical = interval.posterior.merged.bed. Verified by structure. |
| DNase2TF | `dnase2tf/run_dnase2tf_{compact,call}.sh` + `dnase2tf_cli.R` + `dnase2tf_patch.R` + `compact.py` + `footprint_bed.py` (verbatim) + `dnase2tf_split.py` + `dnase2tf_merge.py` + `run_peakseq_build.sh` + `peakseq_compile.py` | 4-step two-container call path + separate PeakSeq mapdir tool (`build_peakseq_mapdir`). Needs assemseqdir + mapdir (build once or must-prestage). Verified by structure. |

| ChromBPNet (**GPU**, two-container) | `chrombpnet/run_chrombpnet.sh` + `run_chrombpnet_contribs.sh` + `run_finemo_hits.sh` + `chrombpnet_export_bed.py` + `finemo_hits_to_bed.py` + `vendor/{pipelines,parsers}.py` + `vendor/{ATAC,DNASE}.ref.minimal.txt` | 3 steps: **train** (chrombpnet — pipeline.py steps 0–8.2, writes the secondary `marginal_footprints.bed`), **contribs** (chrombpnet — `contribs_bw` over all peaks), **finemo** (finemo image — `extract-regions` → `call-hits` → canonical `footprints.bed`). Steps 2–3 port `tmp_scripts/chrombpnet_contribs_finemo.sh`; the BED conversion is `build_finemo_bed`. `{assay}`: ATAC-seq/scATAC → `-d ATAC`, DNase-seq → `-d DNASE`. Vendored patches bound over the image's `pipelines.py`/`parsers.py` so `--plus-shift/--minus-shift` are honored. **Deaminase not supported yet** — exits 3. Verified by structure/render + unit tests on both BED conversions. |

### Upstream prep stages

Benchmark **stage order** for scATAC / deaminase (vs `run_*_benchmark.py`):
**`plan_prep_chain`** MCP tool and **`docs/prep_chain_benchmark_parity.md`**.

| Stage | Driver | Source ported |
|-------|--------|---------------|
| peaks | `peaks/run_peak_calling.sh` + `filter_peaks.py` | MACS2 + filter/subset → `peaks.narrowPeak`. |
| pseudocutsite | `deaminase/run_pseudocutsite.sh` + `pseudocutsite_scan.py` | deaminase BAM → `pseudo_cutsite.bam` (pipeline `deaminase_pseudocutsite`). |
| deaminase_prep | `deaminase/run_deaminase_prep.sh` | FASTQ → filtered BAM (fastp + bwa + markdup). |
| scatac_pseudobulk | `scatac_pseudobulk/run_scatac_pseudobulk.sh` + `aggregate_fragments.py` | fragments.tsv.gz → `pseudo_bulk.bam` (merge-all / library / by-celltype). |
| downsample | `downsample/run_downsample.sh` | samtools `--subsample` → `downsampled.bam` (read / cell / site — see prep_chain plan). |
| peaks_fimo | `peaks_fimo/run_peaks_fimo.sh` + `peaks_fimo_cli.py` | peaks ∩ FIMO → evaluate-ready `footprints.bed`. |

### Downstream stages

| Stage | Driver | Source ported |
|-------|--------|---------------|
| motif | `motif/run_motif.sh` + `motif_annotate_cli.py` | footprint_motif worker → `footprints_scored.bed` + FIMO∩ annotations. |
| motif_import | `motif/run_motif_import.sh` + `motif_native_import_cli.py` | Native TF labels from BED col4 (informed callers; no second FIMO). |
| evaluate | `evaluate/run_evaluate.sh` + `evaluate_cli.py` + `evaluate_prepare.py` | Resolves `footprints_scored.bed`; optional DHS / min-score filters; vendored `run_evaluation` → `metrics.json`. |
| ldsc | `ldsc/run_ldsc.sh` + `ldsc_cli.py` + `vendor/{make_anno.R,merge_annot.py,patch_ldsc_py3.py}` | `--stage annot-l2` writes a thin footprint LD score once; `--stage h2` regresses one trait against the published baseline LD scores plus that footprint. `merge_annot.py` remains for older merged-annot runs. |
| finemapping | `finemapping/run_finemapping.sh` + `finemapping_cli.py` + `vendor/{run_block.sh,susie_rss.R}` | utils/finemapping.py per-locus path: significance scan → distance clumping → plink `--r2 square` → `susie_rss` → `pip.bed`. **Smoke-tested green**: 5/5 top-PIP SNPs landed in the causal window. |
| gchromvar | `gchromvar/run_gchromvar.sh` + `vendor/{build_ct_counts_se.R,run_gchromvar_trait.R}` | footprint-mode counts SE + `computeWeightedDeviations`. **Smoke-tested green** on the PIP BED from the finemapping run; z-scores flip sign when the cell types are swapped. |
| peakseq_mapdir | `dnase2tf/run_peakseq_build.sh` + `peakseq_compile.py` | DNase2TF step4 PeakSeq mappability → `references.mapdir` (`build_peakseq_mapdir`). |
| hint_rgtdata | `hint/run_rgtdata_bootstrap.sh` | HINT step2 extract + optional `setupGenomicData` (`ensure_hint_rgtdata`; fetch needs network / must-prestage). |

All five run in **biotools** (LDSC lives at `/opt/ldsc`, plus plink/plink2, susieR,
chromVAR, gchromVAR) — there is no separate ldsc/gchromvar/finemap image. motif and
evaluate reach the pipeline modules vendored verbatim under `_vendor_pipeline/`
(see its README) rather than reimplementing the metrics.

scPrinter is one method. Its command list retains direct PRINT,
learned seq2PRINT, and Step 4.8 FiNeMo footprint calls. `PRINT` and
`scPrinter-PRINT` are input aliases of that method, not a second caller.

## The contract each driver must satisfy

1. Read inputs from the CLI flags the registry passes (see each tool's `commands:`).
2. Write its primary output to `{outdir}` — for callers, a BED at
   `{outdir}/footprints.bed` (matches the registry `outputs.footprints`).
3. Exit non-zero on failure so the job is marked failed.

## Keeping drivers aligned with `benchmark/pipeline`

**Rule:** When you change a caller's **in-container behavior** in
`benchmark/pipeline/pipelines/<tool>/` (argv, assay shifts, Python vs `python3`,
image-specific paths, output names), update the matching **`drivers/<tool>/`**
in the same change (or immediately after). MCP jobs do **not** import
`HINTPipeline` / `run_hint.py`; they only run what is bind-mounted from
`drivers/`. HPC and workstation MCP can diverge silently if pipeline moves and
drivers do not.

| What changed in pipeline | Update in MCP |
|--------------------------|---------------|
| Container command in `pipeline.py` / `*_common.py` | Same step in `drivers/<tool>/run_*.sh` (or split step in `registry/tools.yaml`) |
| Shared Python under `pipelines/` used by evaluate/motif/etc. | `drivers/_vendor_pipeline/` via `scripts/sync_vendor_pipeline.py` (manifest `replace`/`pin`) |
| Prep / downsample / pseudocutsite | Matching `drivers/<stage>/` + `docs/prep_chain_benchmark_parity.md` |
| Benchmark knobs (`max_iter`, Wellington `-fp`, …) | `registry/tools.yaml` `benchmark_defaults` + `method_config` + driver env |

**Checklist after a pipeline caller fix**

1. Edit `drivers/<tool>/` so container steps match pipeline (use `drivers/_lib/py.sh`
   for Python inside legacy images — hint/mltools expose `python`, not always `python3`).
2. `python3 scripts/sync_vendor_pipeline.py` — fix drift if vendored modules moved.
3. `python3 tests/test_regressions.py` (no containers required for many checks).
4. On the execution host: MCP tool **`sync_drivers`** so `paths.drivers_dir` matches
   this repo (bind source is **not** baked into `.sif` files).

Orchestration may differ by design (pipeline Slurm arrays vs MCP single job); science
and in-container commands should still match. See per-tool notes (e.g.
`docs/mscentipede_benchmark_parity.md`).

## Porting your existing code

You already wrote these drivers for benchmarking (in the HPC pipeline's
`pipelines/<tool>/`). Copy that logic into the matching `drivers/<tool>/` file here
and adjust its argument parsing to the registry's flags. Remaining stubs **exit 1
with "NOT YET PORTED"** on purpose — a tool won't silently produce garbage; it fails
loudly until you drop the real driver in.

### Worked example: PIQ (`command_status: ported`)

`drivers/piq/run_piq.sh` (+ `common.hg38.r`) is a faithful port of the validated
pipeline, restructured to run **inside** `piq.sif` as one entrypoint:

- Source: `pipelines/piq/pipeline.py` (bam2rdata → per-motif pwmmatch → per-motif
  pertf), `pipelines/piq/common.hg38.r` (config), `pipelines/piq_benchmark/piq_bed.py`
  (calls → `footprints.bed`).
- Written in **bash + awk** (no Python), because the PIQ image is R-only — the
  original Python orchestration ran on the *host*; here it runs in-container.
- PIQ's R scripts (`bam2rdata.r`, `pwmmatch.exact.r`, `pertf.r`) are NOT copied —
  they live in the image at `--container-root` (`/app/piq-single`).

Use it as the template for porting the other glue tools. Points to confirm against
your image when porting: the in-image script directory (`container-root`), the input
format (PIQ expects a JASPAR PFM as `motif_db`), and the calls→BED column mapping.
