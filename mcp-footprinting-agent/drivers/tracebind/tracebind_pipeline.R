#!/usr/bin/env Rscript
# TraceBIND full pipeline (mitochondrial finetuning + mito FDR + peak footprints).
# Vendored into the MCP drivers so a run does not need the pipeline tree.
# CPU image only. Do not point this script at the GPU image.
#
# Args: OUTDIR BAM PEAK_BED REF_FA [THREADS]  (THREADS defaults to 16)
#   REF_FA: hg38 reference FASTA for all sequence extraction and predictBias (e.g.
#     {your hg38 fasta}). This pipeline does not call BSgenome.Hsapiens.UCSC.hg38.
#   BAM: paired-end aligned BAM, or "-" when TRACEBIND_FRAGMENTS_INPUT is set (fragments-only: no BAM read).
#
# Optional env:
#   TRACEBIND_SC_ATAC — if "1", Step 1 reads cell barcodes from the BAM (paired-end: tag on mates; see TRACEBIND_BARCODE_TAG).
#     Matches single-cell / snATAC usage in https://github.com/lyx-lin/TraceBind (fragments column 4 = barcode for get_count).
#   TRACEBIND_BARCODE_TAG — BAM tag name (default CB; 10x ATAC, or CR on some pipelines).
#   TRACEBIND_FRAGMENTS_INPUT — optional host path to precomputed fragments.tsv.gz (e.g. Cell Ranger ATAC).
#     Same columns as TraceBIND Step 1 output: chr, 0-based start, exclusive end, barcode; extra columns OK for fread.
#     Skips BAM→fragment conversion. Pass "-" as BAM argv for fragments-only. Mito chromosome for get_count Step 5 is
#     inferred from column 1 of staged fragments (or TRACEBIND_MITO_CHR override). TRACEBIND_FRAG_SAMPLING_ROWS caps
#     read.table rows when sampling chromosome names (default 600000).
#   TRACEBIND_MAX_PEAKS — if set, only first N peaks (after width filter) are footprinted.
#   TRACEBIND_MITO_FDR_SEEDS — e.g. "1:100" (default) or "1:5" for fewer permutations.
#   TRACEBIND_MITO_FDR_REGION — mito region index i for mito_fdr (default 11, per tutorial).
#   TRACEBIND_SKIP_MITO_FDR — if "1", skip mito FDR calibration (still runs finetuning + footprints).
#   TRACEBIND_STEP12_SERIAL — if "1", Step 12 footprints run serially (default: PSOCK workers, not fork — safe after TF).
#   TRACEBIND_STEP12_WORKERS — optional positive integer: PSOCK worker count for step 12 (default: THREADS; capped at THREADS).
#     Each worker sets OMP/MKL/OpenBLAS/TF thread envs to 1 before loading tracebind to avoid N×T oversubscription.
#
# Metrics: OUTDIR/_metrics/step_metrics.tsv (ts_end, step_id, elapsed_sec, maxrss_kb, threads, hostname, exit_code).
#   Live step: OUTDIR/_metrics/current_step.txt (overwritten at each step start) and step_progress.tsv.
#   VmRSS sampled from /proc/self/status at step start/end (approximate peak for that interval).
#   Summarize last run: Rscript summarize_tracebind_metrics.R OUTDIR
#
# Log prefix [R TraceBIND] — distinct from sbatch.sh ([Batch]) and run_apptainer_traceBIND.sh ([Apptainer]).

msg_step <- function(...) cat(paste0("[R TraceBIND] ", ..., "\n"))
msg_info <- function(...) cat(paste0("[R TraceBIND] [Info] ", ..., "\n"))
msg_done <- function(...) cat(paste0("[R TraceBIND] [Done] ", ..., "\n"))
msg_error <- function(...) cat(paste0("[R TraceBIND] [Error] ", ..., "\n"), file = stderr())
msg_blank <- function() cat("\n")

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 4L) {
  msg_error("Usage: tracebind_pipeline.R OUTDIR BAM PEAK_BED REF_FA [THREADS]")
  quit(status = 2L)
}

outdir <- args[[1L]]
bam_path <- args[[2L]]
peak_path <- args[[3L]]
ref_fa <- args[[4L]]
threads <- if (length(args) >= 5L) as.integer(args[[5L]]) else 16L
if (is.na(threads) || threads < 1L) {
  msg_error("THREADS must be a positive integer")
  quit(status = 1L)
}

frag_input_env <- trimws(Sys.getenv("TRACEBIND_FRAGMENTS_INPUT", ""))
bam_trim <- trimws(as.character(bam_path))
bam_placeholder <- identical(bam_trim, "-") || !nzchar(bam_trim)

## Parallel BLAS / TensorFlow helpers (Python finetune + predictBias); must be set before heavy work.
Sys.setenv(
  OMP_NUM_THREADS = as.character(threads),
  MKL_NUM_THREADS = as.character(threads),
  OPENBLAS_NUM_THREADS = as.character(threads),
  NUMEXPR_NUM_THREADS = as.character(threads)
)

dir.create(outdir, recursive = TRUE, showWarnings = FALSE)
metrics_dir <- file.path(outdir, "_metrics")
dir.create(metrics_dir, recursive = TRUE, showWarnings = FALSE)
metrics_tsv <- file.path(metrics_dir, "step_metrics.tsv")
if (!file.exists(metrics_tsv) || file.info(metrics_tsv)$size == 0L) {
  cat("ts_end\tstep_id\telapsed_sec\tmaxrss_kb\tthreads\thostname\texit_code\n", file = metrics_tsv)
}
ncores_tracebind <- max(1L, threads)

tracebind_vm_rss_kb <- function() {
  f <- "/proc/self/status"
  if (!file.exists(f)) {
    return(NA_real_)
  }
  ln <- readLines(f, warn = FALSE)
  hit <- grep("^VmRSS:", ln, value = TRUE)
  if (!length(hit)) {
    return(NA_real_)
  }
  parts <- strsplit(trimws(hit[[1L]]), "\\s+", perl = TRUE)[[1L]]
  np <- length(parts)
  if (np >= 2L && parts[[np]] == "kB") {
    suppressWarnings(as.numeric(parts[[np - 1L]]))
  } else {
    NA_real_
  }
}

tracebind_mark_current_step <- function(step_id) {
  host <- as.character(Sys.info()[["nodename"]])
  ts <- format(Sys.time(), "%Y-%m-%dT%H:%M:%S")
  cur <- file.path(metrics_dir, "current_step.txt")
  cat(sprintf("%s\t%s\t%s\n", ts, step_id, host), file = cur)
  prog <- file.path(metrics_dir, "step_progress.tsv")
  if (!file.exists(prog) || file.info(prog)$size == 0L) {
    cat("ts_start\tstep_id\thost\tevent\n", file = prog)
  }
  cat(sprintf("%s\t%s\t%s\tstart\n", ts, step_id, host), file = prog, append = TRUE)
  msg_info(paste0("[Progress] step ", step_id, " started at ", ts, " host=", host))
}

tracebind_step_start <- function(step_id) {
  tracebind_mark_current_step(step_id)
  list(id = step_id, t0 = proc.time()[[3L]], rss0 = tracebind_vm_rss_kb())
}

tracebind_step_end <- function(st, exit_code = 0L) {
  t1 <- proc.time()[[3L]]
  rss1 <- tracebind_vm_rss_kb()
  elapsed <- t1 - st$t0
  peak_rss <- max(c(st$rss0, rss1), na.rm = TRUE)
  if (!is.finite(peak_rss)) {
    peak_rss <- NA_real_
  }
  rss_s <- if (is.na(peak_rss)) {
    "NA"
  } else {
    sprintf("%.0f", peak_rss)
  }
  host <- as.character(Sys.info()[["nodename"]])
  line <- sprintf(
    "%s\t%s\t%.3f\t%s\t%d\t%s\t%d\n",
    format(Sys.time(), "%Y-%m-%dT%H:%M:%S"),
    st$id,
    elapsed,
    rss_s,
    as.integer(threads),
    host,
    as.integer(exit_code)
  )
  cat(line, file = metrics_tsv, append = TRUE)
  msg_info(paste0(
    "[Metrics] ", st$id, " elapsed=", sprintf("%.2f", elapsed),
    "s maxrss_kb=", rss_s, " threads=", threads
  ))
}

msg_step("0 — Validate inputs and load packages")
tb_st0 <- tracebind_step_start("0")
msg_info(paste0("OUTDIR: ", outdir))
msg_info(paste0("BAM: ", bam_path))
msg_info(paste0("PEAK_BED: ", peak_path))
msg_info(paste0("REF_FA (documented): ", ref_fa))
msg_info(paste0("THREADS: ", threads))

if (!nzchar(frag_input_env)) {
  if (bam_placeholder || !file.exists(bam_path)) {
    msg_error("BAM must be an existing file, or pass TRACEBIND_FRAGMENTS_INPUT and pass \"-\" as BAM.")
    quit(status = 1L)
  }
} else if (!bam_placeholder && nzchar(bam_trim) && !file.exists(bam_path)) {
  msg_error(paste("Optional BAM not found:", bam_path))
  quit(status = 1L)
}
if (nzchar(frag_input_env) && !file.exists(frag_input_env)) {
  msg_error(paste("TRACEBIND_FRAGMENTS_INPUT not found:", frag_input_env))
  quit(status = 1L)
}
if (!file.exists(peak_path)) {
  msg_error(paste("PEAK_BED not found:", peak_path))
  quit(status = 1L)
}

## Must be set before loading reticulate (otherwise reticulate may try to download uv / wrong Python).
Sys.setenv(
  RETICULATE_PYTHON = "/usr/bin/python3",
  RETICULATE_USE_UV = "0"
)

suppressPackageStartupMessages({
  library(reticulate)
  reticulate::use_python("/usr/bin/python3", required = TRUE)
  library(tracebind)
  library(dplyr)
  library(GenomicAlignments)
  library(GenomeInfoDb)
  library(Rsamtools)
  library(GenomicRanges)
  library(IRanges)
  library(Biostrings)
  library(pbmcapply)
  library(foreach)
  library(doSNOW)
})

## Sequence source: always REF_FA (Rsamtools::FaFile) + local get_bias_from_fa — no BSgenome package.
msg_info(paste("Genome FASTA (mito contexts + Tn5 bias):", ref_fa))

work <- file.path(outdir, "work")
mito_dir <- file.path(outdir, "mito")
shared_dir <- file.path(outdir, "shared")
mito_bias_dir <- file.path(outdir, "mito_bias_pred")
peaks_dir <- file.path(outdir, "peaks")
results_dir <- file.path(outdir, "results")
finetune_cwd <- file.path(outdir, "finetune_python")
for (d in c(work, mito_dir, shared_dir, mito_bias_dir, peaks_dir, results_dir, finetune_cwd)) {
  dir.create(d, recursive = TRUE, showWarnings = FALSE)
}

msg_info(paste("Metrics TSV:", metrics_tsv, "| ncores_tracebind:", ncores_tracebind))

## ---------------------------------------------------------------------------
## Local fix: tracebind::mito_downsample uses undefined `ncore` (should be nCore)
## Empty / zero-coverage mito (e.g. *_test.bam without chrM) must not call NB_footprintings(t() on empty).
## ---------------------------------------------------------------------------
empty_mito_binding_df <- function() {
  d <- data.frame(
    width = numeric(0),
    position = numeric(0),
    minus_log_p_value = numeric(0),
    mean_coverage = numeric(0)
  )
  d
}

mito_downsample_fixed <- function(mito_counts, mito_bias, mito_regions, i, average_insertion,
                                  model = "binomial", nCore = 2L) {
  bardata <- tracebind::get_bardata(
    counts = mito_counts,
    regionsBed = mito_regions,
    bias = mito_bias[i, seq_len(length(mito_regions$start[i]:mito_regions$end[i]))],
    i = i,
    groupIDs = unique(mito_counts[[i]]$group)
  )
  if (nrow(bardata) < 1L) {
    return(empty_mito_binding_df())
  }
  mu_ins <- mean(bardata$Tn5Insertion, na.rm = TRUE)
  if (!is.finite(mu_ins) || mu_ins < 1e-12) {
    return(empty_mito_binding_df())
  }
  ratio <- average_insertion / mu_ins
  if (!is.finite(ratio) || ratio <= 0) {
    return(empty_mito_binding_df())
  }
  if (model == "binomial") {
    bardata$downsampled_Tn5Insertion <- apply(bardata["Tn5Insertion"], 1L, function(x) {
      stats::rbinom(n = 1L, size = x, prob = min(ratio, 1))
    })
  } else if (model == "poisson") {
    bardata$downsampled_Tn5Insertion <- apply(bardata["Tn5Insertion"], 1L, function(x) {
      stats::rpois(n = 1L, lambda = x * ratio)
    })
  } else {
    stop("invalid downsampling model")
  }
  nb_fp_cores_mito <- 1L
  footprinting_results <- tryCatch(
    tracebind::NB_footprintings(
      Tn5Insertion = bardata$downsampled_Tn5Insertion,
      pred_bias = bardata$pred_bias,
      positions = bardata$position,
      p.adjust.method = "BH",
      nCores = nb_fp_cores_mito
    ),
    error = function(e) NULL
  )
  if (is.null(footprinting_results)) {
    return(empty_mito_binding_df())
  }
  p_value_matrix <- footprinting_results[["pval"]]
  effect_size_matrix <- footprinting_results[["effect_size"]]
  binding_sites_freezed <- tryCatch(
    tracebind::binding_sites_pval(
      p_value_matrix,
      width_threshold = 10L,
      pval_threshold = 1
    ),
    error = function(e) empty_mito_binding_df()[, 1:3]
  )
  if (nrow(binding_sites_freezed) < 1L) {
    return(empty_mito_binding_df())
  }
  binding_sites_freezed$mean_coverage <- rep(NA_real_, nrow(binding_sites_freezed))
  for (index in seq_len(nrow(binding_sites_freezed))) {
    positions_1 <- (binding_sites_freezed$position[index] - binding_sites_freezed$width[index] / 2 - 1L):
      (binding_sites_freezed$position[index] - 1L - binding_sites_freezed$width[index] * 3 / 2)
    positions_2 <- (binding_sites_freezed$position[index] + binding_sites_freezed$width[index] / 2 + 1L):
      (binding_sites_freezed$position[index] + 1L + binding_sites_freezed$width[index] * 3 / 2)
    mean_coverage <- min(
      mean(bardata[bardata$position %in% positions_1, "downsampled_Tn5Insertion"]),
      mean(bardata[bardata$position %in% positions_2, "downsampled_Tn5Insertion"])
    )
    binding_sites_freezed[index, "mean_coverage"] <- mean_coverage
  }
  binding_sites_freezed
}

mito_downsamples_fixed <- function(mito_counts, mito_bias, mito_regions, i, average_insertions,
                                   model = "binomial", nCore = 2L) {
  binding_sites <- lapply(average_insertions, function(average_insertion) {
    mito_downsample_fixed(
      mito_counts, mito_bias, mito_regions,
      i = i, average_insertion = average_insertion,
      model = model, nCore = nCore
    )
  })
  do.call(rbind, binding_sites)
}

mito_fdr_fixed <- function(mito_counts, mito_bias, mito_regions, i, seeds, average_insertions,
                           model = "binomial", alpha = 0.05, nCore = 2L) {
  thresholds <- lapply(seeds, function(k) {
    set.seed(k)
    mito_downsamples_fixed(
      mito_counts, mito_bias, mito_regions,
      i = i, average_insertions = average_insertions,
      model = model, nCore = nCore
    )
  })
  thresholds <- do.call(rbind, thresholds)
  if (nrow(thresholds) < 1L) {
    msg_info("mito_fdr: no footprint rows from downsampling — empty logp (e.g. chrM absent in BAM)")
    return(data.frame(
      labels = character(0), count = integer(0),
      threshold = numeric(0), smoothed_threshold = numeric(0)
    ))
  }
  mc <- thresholds$mean_coverage
  if (all(!is.finite(mc))) {
    msg_info("mito_fdr: mean_coverage all non-finite — empty logp")
    return(data.frame(
      labels = character(0), count = integer(0),
      threshold = numeric(0), smoothed_threshold = numeric(0)
    ))
  }
  lab <- seq(0, 40, 0.2)
  breaks <- c(0, sapply(seq_len(length(lab) - 1L), function(j) mean(c(lab[j], lab[j + 1L]))), Inf)
  thresholds$labels <- cut(as.numeric(thresholds$mean_coverage), breaks = breaks, labels = as.character(lab), right = FALSE)
  u <- unique(as.character(stats::na.omit(thresholds$labels)))
  logp <- data.frame(
    labels = u,
    count = NA_integer_,
    threshold = NA_real_,
    stringsAsFactors = FALSE
  )
  for (j in seq_len(nrow(logp))) {
    sub <- thresholds$minus_log_p_value[as.character(thresholds$labels) == logp$labels[j]]
    sub <- sub[is.finite(sub)]
    logp$count[j] <- length(sub)
    logp$threshold[j] <- if (length(sub)) stats::quantile(sub, alpha) else NA_real_
  }
  logp <- logp[is.finite(logp$threshold), , drop = FALSE]
  logp$smoothed_threshold <- logp$threshold
  if (nrow(logp) > 4L) {
    logp$smoothed_threshold[3L:(nrow(logp) - 2L)] <- sapply(3L:(nrow(logp) - 2L), function(ii) {
      mean(logp$threshold[(ii - 2L):(ii + 2L)])
    })
  }
  logp <- logp[seq_len(min(150L, nrow(logp))), , drop = FALSE]
  logp
}

## Same logic as tracebind::get_bias but uses REF FASTA (FaFile) instead of BSgenome.Hsapiens.UCSC.hg38
## (avoids BiocManager::install of ~700 MB data package). CWD must be writable for args.txt before py_run_file.
get_bias_from_fa <- function(regionsBed, fa, save_path, model_path, model_use, nCores = 2L, chunkSize = 2000L) {
  regions <- GenomicRanges::GRanges(
    seqnames = regionsBed$chr,
    ranges = IRanges::IRanges(start = regionsBed$start, end = regionsBed$end)
  )
  GenomicRanges::width(regions) <- max(GenomicRanges::width(regions))
  contextRadius <- 50L
  contextLen <- 2L * contextRadius + 1L
  rsfile <- paste0(save_path, "regionSeqs.txt")
  if (!file.exists(rsfile)) {
    ## Steps 8/10 run after TensorFlow finetuning (step 7). Fork-based mclapply then breaks reticulate/TF
    ## and predictBias.py multiprocessing can surface opaque KeyError failures (see Mono pe_bulk).
    regionSeqs <- lapply(
      seq_len(length(regions)),
      function(regionInd) {
        range <- regions[regionInd]
        as.character(Rsamtools::getSeq(
          fa,
          GenomicRanges::GRanges(
            GenomicRanges::seqnames(range),
            IRanges::IRanges(
              start = GenomicRanges::start(range) - contextRadius,
              width = GenomicRanges::width(range) + contextLen - 1L
            )
          )
        ))
      }
    )
    regionSeqs <- as.character(unlist(regionSeqs, use.names = FALSE))
    utils::write.table(regionSeqs, rsfile, quote = FALSE, col.names = FALSE, row.names = FALSE)
  }
  utils::write.table(
    c(model_path, save_path, model_use, chunkSize),
    "args.txt", quote = FALSE, col.names = FALSE, row.names = FALSE
  )
  chunk_dir <- paste0(save_path, "chunked_bias_pred")
  if (file.exists(chunk_dir)) {
    unlink(chunk_dir, recursive = TRUE, force = TRUE)
  }
  old_thread_env <- Sys.getenv(c("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"), unset = NA)
  Sys.setenv(
    OMP_NUM_THREADS = "1",
    MKL_NUM_THREADS = "1",
    OPENBLAS_NUM_THREADS = "1"
  )
  on.exit(
    {
      for (key in c("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS")) {
        val <- old_thread_env[[key]]
        if (is.na(val)) {
          Sys.unsetenv(key)
        } else {
          do.call(Sys.setenv, setNames(list(val), key))
        }
      }
    },
    add = TRUE
  )
  reticulate::py_run_file(system.file("python", "predictBias.py", package = "tracebind"))
  pred_bias <- utils::read.table(paste0(save_path, "pred_bias.txt"))
  pred_bias[pred_bias <= 0] <- 1e-10
  utils::write.table(pred_bias, paste0(save_path, "pred_bias.txt"))
  invisible(pred_bias)
}

tracebind_step_end(tb_st0, 0L)
msg_done("Step 0 finished — packages loaded")
msg_blank()

## ---------------------------------------------------------------------------
## Step 1 — BAM → fragments.tsv.gz (chr, 0-based start, exclusive end, barcode)
## ---------------------------------------------------------------------------
sc_atac <- identical(trimws(Sys.getenv("TRACEBIND_SC_ATAC", "")), "1")
bc_tag <- trimws(Sys.getenv("TRACEBIND_BARCODE_TAG", "CB"))
if (!nzchar(bc_tag)) {
  bc_tag <- "CB"
}
tb_st1 <- tracebind_step_start("1")
frag_gz <- file.path(work, "fragments.tsv.gz")

## Barcode column must be safe for TSV (no tabs / newlines).
sanitize_barcode <- function(x) {
  x <- as.character(x)
  x <- gsub("[\t\r\n]", "", x)
  x <- trimws(x)
  x[!nzchar(x)] <- NA_character_
  x
}

paired_end_mode <- TRUE
nfrag <- 0L

if (nzchar(frag_input_env)) {
  msg_step("1 — Ingest precomputed fragments.tsv.gz (skip BAM conversion)")
  msg_info(paste("TRACEBIND_FRAGMENTS_INPUT:", frag_input_env))
  msg_info(paste0("Writing: ", frag_gz))
  src <- normalizePath(frag_input_env, mustWork = TRUE)
  okcp <- file.copy(src, frag_gz, overwrite = TRUE)
  if (!isTRUE(okcp) || !file.exists(frag_gz)) {
    msg_error("Failed to copy TRACEBIND_FRAGMENTS_INPUT to work/fragments.tsv.gz")
    quit(status = 1L)
  }
  fi <- file.info(frag_gz)
  if (is.na(fi$size) || fi$size < 20L) {
    msg_error("Precomputed fragments file is empty or too small")
    quit(status = 1L)
  }
  paired_end_mode <- TRUE
  msg_info("Precomputed fragments: pairedEnd=TRUE for get_count (e.g. Cell Ranger ATAC TSV)")
} else {
  if (sc_atac) {
    msg_step("1 — Convert BAM to fragment TSV (paired-end, single-cell barcode tag)")
  } else {
    msg_step("1 — Convert BAM to fragment TSV (paired-end, bulk barcode)")
  }
  msg_info(paste0("Writing: ", frag_gz))
  if (sc_atac) {
    msg_info(paste0("SC mode: barcode BAM tag = ", bc_tag))
  }

if (!sc_atac) {
  bf <- Rsamtools::BamFile(bam_path, yieldSize = 2000000L)
  open(bf)
  bam_param <- Rsamtools::ScanBamParam(
    flag = Rsamtools::scanBamFlag(
      isPaired = TRUE,
      isProperPair = TRUE,
      isUnmappedQuery = FALSE,
      hasUnmappedMate = FALSE
    )
  )
  gzcon <- gzfile(frag_gz, "w")
  repeat {
    chunk <- tryCatch(
      GenomicAlignments::readGAlignmentPairs(bf, param = bam_param),
      error = function(e) NULL
    )
    if (is.null(chunk) || length(chunk) == 0L) break
    tryCatch(
      GenomeInfoDb::seqlevelsStyle(chunk) <- "UCSC",
      error = function(e) invisible(NULL)
    )
    p1 <- GenomicAlignments::first(chunk)
    p2 <- GenomicAlignments::last(chunk)
    frag_start1 <- pmin(BiocGenerics::start(p1), BiocGenerics::start(p2))
    frag_end1 <- pmax(BiocGenerics::end(p1), BiocGenerics::end(p2))
    bed0 <- frag_start1 - 1L
    bed_end_excl <- frag_end1
    w <- bed_end_excl - bed0
    keep <- w >= 20L & w <= 5000L
    if (any(keep)) {
      lines <- paste(
        as.character(GenomicRanges::seqnames(p1))[keep],
        bed0[keep],
        bed_end_excl[keep],
        "bulk",
        sep = "\t"
      )
      writeLines(lines, gzcon)
      nfrag <- nfrag + sum(keep)
    }
  }
  close(gzcon)
  close(bf)
} else {
  bf <- Rsamtools::BamFile(bam_path, yieldSize = 2000000L)
  open(bf)
  bam_param <- Rsamtools::ScanBamParam(
    flag = Rsamtools::scanBamFlag(
      isPaired = TRUE,
      isProperPair = TRUE,
      isUnmappedQuery = FALSE,
      hasUnmappedMate = FALSE
    ),
    tag = bc_tag
  )
  gzcon <- gzfile(frag_gz, "w")
  repeat {
    chunk <- tryCatch(
      GenomicAlignments::readGAlignmentPairs(bf, param = bam_param),
      error = function(e) NULL
    )
    if (is.null(chunk) || length(chunk) == 0L) break
    tryCatch(
      GenomeInfoDb::seqlevelsStyle(chunk) <- "UCSC",
      error = function(e) invisible(NULL)
    )
    p1 <- GenomicAlignments::first(chunk)
    p2 <- GenomicAlignments::last(chunk)
    mc1 <- S4Vectors::mcols(p1)
    barcodes <- if (!is.null(mc1) && bc_tag %in% colnames(mc1)) {
      sanitize_barcode(mc1[[bc_tag]])
    } else {
      rep(NA_character_, length(p1))
    }
    frag_start1 <- pmin(BiocGenerics::start(p1), BiocGenerics::start(p2))
    frag_end1 <- pmax(BiocGenerics::end(p1), BiocGenerics::end(p2))
    bed0 <- frag_start1 - 1L
    bed_end_excl <- frag_end1
    w <- bed_end_excl - bed0
    keep <- w >= 20L & w <= 5000L & !is.na(barcodes)
    if (any(keep)) {
      lines <- paste(
        as.character(GenomicRanges::seqnames(p1))[keep],
        bed0[keep],
        bed_end_excl[keep],
        barcodes[keep],
        sep = "\t"
      )
      writeLines(lines, gzcon)
      nfrag <- nfrag + sum(keep)
    }
  }
  close(gzcon)
  close(bf)
}

## Coordinate-sorted BAMs often yield 0 pairs; fall back to single-end cleavage sites (5' end).
if (nfrag < 1L) {
  msg_info("No proper pairs from readGAlignmentPairs — falling back to single-end cleavage fragments (5' position)")
  paired_end_mode <- FALSE
  bf <- Rsamtools::BamFile(bam_path, yieldSize = 2000000L)
  open(bf)
  if (sc_atac) {
    se_param <- Rsamtools::ScanBamParam(
      flag = Rsamtools::scanBamFlag(
        isDuplicate = FALSE,
        isUnmappedQuery = FALSE,
        isSecondaryAlignment = FALSE,
        isSupplementaryAlignment = FALSE
      ),
      tag = bc_tag
    )
  } else {
    se_param <- Rsamtools::ScanBamParam(
      flag = Rsamtools::scanBamFlag(
        isDuplicate = FALSE,
        isUnmappedQuery = FALSE,
        isSecondaryAlignment = FALSE,
        isSupplementaryAlignment = FALSE
      )
    )
  }
  gzcon <- gzfile(frag_gz, "w")
  repeat {
    ga <- tryCatch(
      GenomicAlignments::readGAlignments(bf, param = se_param),
      error = function(e) NULL
    )
    if (is.null(ga) || length(ga) == 0L) break
    tryCatch(
      GenomeInfoDb::seqlevelsStyle(ga) <- "UCSC",
      error = function(e) invisible(NULL)
    )
    gr <- GenomicRanges::granges(ga)
    st <- as.character(BiocGenerics::strand(ga))
    pos1 <- BiocGenerics::start(gr)
    pos1[st == "-"] <- BiocGenerics::end(gr)[st == "-"]
    chrom <- as.character(GenomicRanges::seqnames(gr))
    bed0 <- pos1 - 1L
    bed1 <- pos1
    if (sc_atac) {
      mcg <- S4Vectors::mcols(ga)
      barcodes <- if (!is.null(mcg) && bc_tag %in% colnames(mcg)) {
        sanitize_barcode(mcg[[bc_tag]])
      } else {
        rep(NA_character_, length(ga))
      }
      ok <- !is.na(barcodes)
      if (any(ok)) {
        lines <- paste(chrom[ok], bed0[ok], bed1[ok], barcodes[ok], sep = "\t")
        writeLines(lines, gzcon)
        nfrag <- nfrag + sum(ok)
      }
    } else {
      lines <- paste(chrom, bed0, bed1, "bulk", sep = "\t")
      writeLines(lines, gzcon)
      nfrag <- nfrag + length(ga)
    }
  }
  close(gzcon)
  close(bf)
}

msg_info(paste0("Fragment mode: ", if (paired_end_mode) "paired-end intervals" else "single-end cuts"))
msg_info(paste("Fragment lines written:", nfrag))
if (nfrag < 1L) {
  msg_error("No fragments extracted from BAM — check path and alignment format")
  quit(status = 1L)
}
}
tracebind_step_end(tb_st1, 0L)
msg_done("Step 1 finished — fragments ready")
msg_blank()

## ---------------------------------------------------------------------------
## Step 2 — Peak BED (narrowPeak → chr, 1-based inclusive start/end for tracebind)
## ---------------------------------------------------------------------------
msg_step("2 — Load and filter peak BED")
tb_st2 <- tracebind_step_start("2")
peak_raw <- utils::read.table(peak_path, header = FALSE, comment.char = "", stringsAsFactors = FALSE)
peak_bed <- peak_raw[, 1:3, drop = FALSE]
colnames(peak_bed) <- c("chr", "start0", "end_excl")
peak_bed$start <- peak_bed$start0 + 1L
peak_bed$end <- peak_bed$end_excl
peak_bed$width <- peak_bed$end - peak_bed$start + 1L
peak_bed <- peak_bed[peak_bed$width >= 100L, , drop = FALSE]
max_peaks <- Sys.getenv("TRACEBIND_MAX_PEAKS", "")
if (nzchar(max_peaks)) {
  mp <- suppressWarnings(as.integer(max_peaks))
  if (!is.na(mp) && mp > 0L) {
    peak_bed <- peak_bed[seq_len(min(mp, nrow(peak_bed))), , drop = FALSE]
    msg_info(paste("TRACEBIND_MAX_PEAKS applied:", mp))
  }
}
regions_peak <- peak_bed[, c("chr", "start", "end")]
msg_info(paste("Peaks retained for footprinting:", nrow(regions_peak)))
if (nrow(regions_peak) < 1L) {
  msg_error("No peaks after filtering")
  quit(status = 1L)
}
utils::write.table(regions_peak, file.path(results_dir, "peaks_used.bed"),
  quote = FALSE, row.names = FALSE, col.names = FALSE, sep = "\t"
)
tracebind_step_end(tb_st2, 0L)
msg_done("Step 2 finished — peaks loaded")
msg_blank()

## ---------------------------------------------------------------------------
## Step 3 — Copy bundled PRINT model
## ---------------------------------------------------------------------------
msg_step("3 — Stage PRINT Tn5 model (bundled in tracebind)")
tb_st3 <- tracebind_step_start("3")
bundled_model <- system.file("extdata", "Tn5_NN_model.h5", package = "tracebind")
if (!nzchar(bundled_model) || !file.exists(bundled_model)) {
  msg_error("Bundled Tn5_NN_model.h5 not found in tracebind package")
  quit(status = 1L)
}
file.copy(bundled_model, file.path(shared_dir, "Tn5_NN_model.h5"), overwrite = TRUE)
finetuned_name <- "Tn5_NN_model_sample_finetuned.h5"
tracebind_step_end(tb_st3, 0L)
msg_done("Step 3 finished — PRINT model staged")
msg_blank()

## ---------------------------------------------------------------------------
## Resolve mitochondrial contig and open reference FASTA (used in Step 6 and for mito regions)
## ---------------------------------------------------------------------------
msg_step("3.5 — Reference FASTA: index and mitochondrial contig name")
tb_st35 <- tracebind_step_start("3.5")
## Ensure .fai exists before FaFile::open. If the reference directory is read-only, stage a copy
## under OUTDIR/work/ref/ and build the index there (same basenames as the original FASTA).
ref_fa_orig <- ref_fa
fai_path_of <- function(p) paste0(p, ".fai")
fai0 <- fai_path_of(ref_fa)
if (!file.exists(fai0)) {
  d0 <- dirname(ref_fa)
  can_write <- isTRUE(file.access(d0, 2) == 0L)
  if (can_write) {
    msg_info(paste("Creating FASTA index:", fai0))
    Rsamtools::indexFa(ref_fa)
  } else {
    ref_local <- file.path(work, "ref", basename(ref_fa))
    dir.create(dirname(ref_local), recursive = TRUE, showWarnings = FALSE)
    info_src <- file.info(ref_fa_orig)
    info_local <- if (file.exists(ref_local)) {
      file.info(ref_local)
    } else {
      data.frame(size = 0, row.names = "missing", stringsAsFactors = FALSE)
    }
    need_copy <- !isTRUE(info_local$size == info_src$size) || info_src$size < 1L
    if (need_copy) {
      msg_info("Reference directory is not writable; staging FASTA to OUTDIR/work/ref/ (one-time large copy)")
      okc <- file.copy(ref_fa_orig, ref_local, overwrite = TRUE, copy.date = FALSE)
      if (!isTRUE(okc) || !file.exists(ref_local)) {
        msg_error("Failed to copy reference FASTA into OUTDIR; check disk space and permissions")
        quit(status = 1L)
      }
    } else {
      msg_info("Reusing staged FASTA under OUTDIR/work/ref/")
    }
    ref_fa <- ref_local
    faim <- fai_path_of(ref_fa)
    if (!file.exists(faim)) {
      msg_info(paste("Creating FASTA index:", faim))
      Rsamtools::indexFa(ref_fa)
    }
  }
} else {
  msg_info(paste("Found existing FASTA index:", fai0))
}
msg_info(paste("Using reference FASTA for sequence:", ref_fa))
fa <- Rsamtools::FaFile(ref_fa)
open(fa)
on.exit(close(fa), add = TRUE)
si <- Rsamtools::seqinfo(fa)
sn <- as.character(GenomeInfoDb::seqnames(si))

## get_bias_from_fa stretches every region to the widest retained peak and then
## requests 50 bp of context on both sides. Remove boundary peaks that would
## make that expanded FASTA query invalid.
peak_context_radius <- 50L
peak_width_max <- max(regions_peak$end - regions_peak$start + 1L)
reference_lengths <- GenomeInfoDb::seqlengths(si)
peak_reference_lengths <- as.numeric(reference_lengths[regions_peak$chr])
peak_expanded_start <- as.numeric(regions_peak$start) - peak_context_radius
peak_expanded_end <- as.numeric(regions_peak$start) + peak_width_max - 1L + peak_context_radius
peak_in_reference <- !is.na(peak_reference_lengths) &
  peak_expanded_start >= 1L &
  peak_expanded_end <= peak_reference_lengths
n_boundary_peaks <- sum(!peak_in_reference)
if (n_boundary_peaks > 0L) {
  regions_peak <- regions_peak[peak_in_reference, , drop = FALSE]
  msg_info(paste(
    "Dropped boundary peaks incompatible with expanded bias window:",
    n_boundary_peaks,
    "(max peak width:", peak_width_max, ")"
  ))
}
if (nrow(regions_peak) < 1L) {
  msg_error("No peaks remain after reference-boundary filtering")
  quit(status = 1L)
}
utils::write.table(regions_peak, file.path(results_dir, "peaks_used.bed"),
  quote = FALSE, row.names = FALSE, col.names = FALSE, sep = "\t"
)

mito_chr <- NA_character_
for (nm in c("chrM", "MT", "M")) {
  if (nm %in% sn) {
    mito_chr <- nm
    break
  }
}
if (is.na(mito_chr)) {
  msg_error("Reference FASTA has no chrM / MT / M contig; cannot build mito obsBias")
  quit(status = 1L)
}
mito_chr_ref <- mito_chr
msg_info(paste("Mitochondrial contig in reference FASTA:", mito_chr_ref))

## BAM / fragment may use a different MT name (e.g. chrM vs MT); must match fragment TSV column 1 for get_count Step 5.
mt_override <- trimws(Sys.getenv("TRACEBIND_MITO_CHR", ""))
fr_sampling <- suppressWarnings(as.integer(trimws(Sys.getenv("TRACEBIND_FRAG_SAMPLING_ROWS", ""))))
if (is.na(fr_sampling) || fr_sampling < 100L) {
  fr_sampling <- 600000L
}
mito_prefs <- c("chrM", "MT", "chrMT", "M")

if (nzchar(mt_override)) {
  mito_chr_bam <- mt_override
  msg_info(paste("Mitochondrial contig TRACEBIND_MITO_CHR:", mito_chr_bam))
} else if (nzchar(frag_input_env) && file.exists(frag_gz)) {
  msg_info(paste(
    "Precomputed fragments mode: deriving mito contig from staged",
    frag_gz,
    sprintf("(fragment column 1 sampled, <= %d rows)", fr_sampling)
  ))
  gzpat <- grepl("\\.gz$", frag_gz, ignore.case = TRUE)
  con <- if (gzpat) gzfile(frag_gz, "rt") else file(frag_gz, "rt")
  tbl <- suppressWarnings(utils::read.table(con, nrow = fr_sampling,
    sep = "\t", comment.char = "", quote = "",
    stringsAsFactors = FALSE, fill = TRUE
  ))
  try(close(con), silent = TRUE)
  if (!is.null(tbl) && nrow(tbl) >= 1L && ncol(tbl) >= 1L) {
    uniq_chr <- unique(as.character(tbl[[1L]]))
    mito_chr_bam <- NA_character_
    for (nm in mito_prefs) {
      if (nm %in% uniq_chr) {
        mito_chr_bam <- nm
        break
      }
    }
    if (is.na(mito_chr_bam)) {
      ## Sparse chrM in sampled rows; use reference mitochondrial name (Tutorial Step 5 may get zero counts).
      msg_info(paste(
        "Mitochondrial label not among sampled chromosome names;",
        sprintf("fallback to reference mito chr: %s", mito_chr_ref)
      ))
      mito_chr_bam <- mito_chr_ref
    }
    msg_info(paste("Mitochondrial contig aligned to fragments (overlap with get_count):", mito_chr_bam))
  } else {
    msg_error(paste("Could not read fragment chromosome column from:", frag_gz))
    quit(status = 1L)
  }
} else {
  if (bam_placeholder || !file.exists(bam_path)) {
    msg_error("BAM path required unless TRACEBIND_FRAGMENTS_INPUT is set (STAGED fragments copy).")
    quit(status = 1L)
  }
  bh <- Rsamtools::scanBamHeader(bam_path)
  sq <- names(bh[[1]]$targets)
  mito_chr_bam <- NA_character_
  for (nm in mito_prefs) {
    if (nm %in% sq) {
      mito_chr_bam <- nm
      break
    }
  }
  if (is.na(mito_chr_bam)) {
    msg_error("BAM header has no chrM / MT / M / chrMT contig — cannot align mito reads")
    quit(status = 1L)
  }
  msg_info(paste("Mitochondrial contig from BAM header (overlap with fragments):", mito_chr_bam))
}
tracebind_step_end(tb_st35, 0L)
msg_done("Step 3.5 finished — reference ready")
msg_blank()

## Optional pseudobulk map for tracebind::get_count (recommended for sc-ATAC with many cells);
## aligns with https://github.com/lyx-lin/TraceBind — barcodeGroups: barcodeID + group columns.
barcode_groups_arg <- NULL
bgp <- trimws(Sys.getenv("TRACEBIND_BARCODE_GROUPS", ""))
if (nzchar(bgp)) {
  if (!file.exists(bgp)) {
    msg_error(paste("TRACEBIND_BARCODE_GROUPS file not found:", bgp))
    quit(status = 1L)
  }
  bg <- utils::read.table(bgp, header = FALSE, comment.char = "", stringsAsFactors = FALSE)
  if (ncol(bg) < 2L) {
    msg_error("TRACEBIND_BARCODE_GROUPS TSV must have at least 2 columns: barcodeID, group")
    quit(status = 1L)
  }
  bg <- bg[, 1:2, drop = FALSE]
  colnames(bg) <- c("barcodeID", "group")
  bg$barcodeID <- as.character(bg$barcodeID)
  bg$group <- suppressWarnings(as.integer(bg$group))
  if (any(is.na(bg$group))) {
    msg_error("TRACEBIND_BARCODE_GROUPS: second column must be integer group IDs")
    quit(status = 1L)
  }
  barcode_groups_arg <- bg
  msg_info(paste0("Using TRACEBIND_BARCODE_GROUPS (", nrow(bg), " rows): ", bgp))
}

## ---------------------------------------------------------------------------
## Step 4 — Mitochondrial regions (tutorial: 16 × 1 kb on chrM)
## ---------------------------------------------------------------------------
msg_step("4 — Mitochondrial windows for finetuning")
tb_st4 <- tracebind_step_start("4")
mito_regions <- data.frame(
  chr = rep(mito_chr_bam, 16L),
  start = seq(501L, 15501L, 1000L),
  end = seq(1500L, 16500L, 1000L),
  stringsAsFactors = FALSE
)
tracebind_step_end(tb_st4, 0L)
msg_done("Step 4 finished — mito regions defined")
msg_blank()

## ---------------------------------------------------------------------------
## Step 5 — get_count on chrM (mito)
## ---------------------------------------------------------------------------
msg_step("5 — Count insertions on mitochondrial regions (get_count)")
tb_st5 <- tracebind_step_start("5")
msg_info(paste0("THREADS used as nCores where applicable: ", threads, " (ncores_tracebind=", ncores_tracebind, ")"))
mito_counts <- tracebind::get_count(
  frags_path = frag_gz,
  regionsBed = mito_regions,
  barcodeGroups = barcode_groups_arg,
  chunkSize = 2000L,
  nCores = ncores_tracebind,
  pairedEnd = paired_end_mode,
  startsAre0based = TRUE
)
saveRDS(mito_counts, file.path(mito_dir, "mito_counts.rds"))
tracebind_step_end(tb_st5, 0L)
msg_done("Step 5 finished — mito counts saved")
msg_blank()

## ---------------------------------------------------------------------------
## Step 6 — Observed bias table for finetuning
## ---------------------------------------------------------------------------
msg_step("6 — Build obsBias on chrM (per TraceBIND tutorial)")
tb_st6 <- tracebind_step_start("6")
msg_info("Using REF_FA + FaFile for per-base sequence contexts (no BSgenome package required for this step)")
regions_bp <- data.frame(
  chr = mito_chr_ref,
  start = 501:16500,
  end = 501:16500,
  stringsAsFactors = FALSE
)
gr <- GenomicRanges::GRanges(
  rep(mito_chr_ref, nrow(regions_bp)),
  IRanges::IRanges(regions_bp$start, regions_bp$end)
)
contextRadius <- 50L
contextLen <- 2L * contextRadius + 1L
regionSeqs <- pbmcapply::pbmclapply(
  seq_len(nrow(regions_bp)),
  function(regionInd) {
    range <- gr[regionInd]
    as.character(Rsamtools::getSeq(
      fa,
      GenomicRanges::GRanges(
        GenomicRanges::seqnames(range),
        IRanges::IRanges(
          start = GenomicRanges::start(range) - contextRadius,
          width = GenomicRanges::width(range) + contextLen - 1L
        )
      )
    ))
  },
  mc.cores = ncores_tracebind
)
context <- unlist(regionSeqs, use.names = FALSE)
insertions <- integer(0)
for (reg_i in seq_len(16L)) {
  gi <- unique(mito_counts[[reg_i]]$group)
  insertions <- c(
    insertions,
    tracebind::get_insertions(mito_counts, reg_i, gi, 1000L)
  )
}
obsbias <- data.frame(
  context = context,
  insertions = as.numeric(insertions),
  positions = 501:16500,
  stringsAsFactors = FALSE
)
obsbias$obs_bias <- apply(obsbias, 1L, function(x) {
  pos <- as.numeric(x[3L])
  ins <- as.numeric(x[2L])
  local <- obsbias$insertions[obsbias$positions >= pos - 50L & obsbias$positions <= pos + 50L]
  ins / mean(local)
})
obsbias$BACInd <- rep(1:16, each = 1000L)
index_n <- which(grepl("N", obsbias$context, fixed = TRUE))
obsbias_ft <- obsbias[-index_n, , drop = FALSE]
utils::write.table(obsbias, file.path(mito_dir, "obsBias.tsv"),
  sep = "\t", quote = FALSE, row.names = FALSE
)
utils::write.table(obsbias_ft, file.path(mito_dir, "obsBias_finetuned.tsv"),
  sep = "\t", quote = FALSE, row.names = FALSE
)
tracebind_step_end(tb_st6, 0L)
msg_done("Step 6 finished — obsBias tables written")
msg_blank()

## ---------------------------------------------------------------------------
## Step 7 — Finetune PRINT on mitochondrial obsBias (Python in package)
## ---------------------------------------------------------------------------
msg_step("7 — Finetune PRINT model (finetuned_model)")
tb_st7 <- tracebind_step_start("7")
owd <- getwd()
setwd(finetune_cwd)
on.exit(setwd(owd), add = TRUE)
unlink(file.path(finetune_cwd, "args.txt"), force = TRUE)
tracebind::finetuned_model(
  obsbias_path = file.path(mito_dir, "obsBias_finetuned.tsv"),
  PRINT_model_path = file.path(shared_dir, "Tn5_NN_model.h5"),
  finetuned_model_save_path = paste0(shared_dir, .Platform$file.sep),
  finetuned_model_name = finetuned_name,
  nCores = ncores_tracebind
)
setwd(owd)
if (!file.exists(file.path(shared_dir, finetuned_name))) {
  msg_error(paste("Finetuned model not found:", file.path(shared_dir, finetuned_name)))
  quit(status = 1L)
}
tracebind_step_end(tb_st7, 0L)
msg_done("Step 7 finished — finetuned model saved")
msg_blank()

## ---------------------------------------------------------------------------
## Step 8 — Predict bias on mito with finetuned model (for mito_fdr)
## ---------------------------------------------------------------------------
msg_step("8 — get_bias on mitochondrial regions (finetuned model)")
tb_st8 <- tracebind_step_start("8")
msg_info("Using get_bias_from_fa (REF FASTA) — no BSgenome.Hsapiens.UCSC.hg38 download")
setwd(mito_bias_dir)
unlink("args.txt", force = TRUE)
unlink(Sys.glob(file.path(mito_bias_dir, "*regionSeqs.txt")), force = TRUE)
unlink(Sys.glob(file.path(mito_bias_dir, "*pred_bias.txt")), force = TRUE)
unlink(Sys.glob(file.path(mito_bias_dir, "*chunked_bias_pred")), recursive = TRUE, force = TRUE)
get_bias_from_fa(
  mito_regions,
  fa = fa,
  model_path = paste0(shared_dir, .Platform$file.sep),
  model_use = finetuned_name,
  save_path = file.path(mito_bias_dir, "mito_ft_"),
  nCores = ncores_tracebind,
  chunkSize = 2000L
)
setwd(owd)
mito_bias <- as.matrix(utils::read.table(file.path(mito_bias_dir, "mito_ft_pred_bias.txt")))
tracebind_step_end(tb_st8, 0L)
msg_done("Step 8 finished — mitochondrial predicted bias")
msg_blank()

## ---------------------------------------------------------------------------
## Step 9 — mito_fdr (optional / long-running)
## ---------------------------------------------------------------------------
skip_mito_fdr <- Sys.getenv("TRACEBIND_SKIP_MITO_FDR", "") == "1"
if (skip_mito_fdr) {
  msg_step("9 — Skip mito FDR (TRACEBIND_SKIP_MITO_FDR=1)")
  tb_st9 <- tracebind_step_start("9_skip")
  tracebind_step_end(tb_st9, 0L)
  msg_done("Step 9 skipped")
} else {
  msg_step("9 — Mitochondrial FDR calibration (mito_fdr; may take a long time)")
  tb_st9 <- tracebind_step_start("9")
  seeds_txt <- trimws(Sys.getenv("TRACEBIND_MITO_FDR_SEEDS", "1:100"))
  if (!nzchar(seeds_txt)) {
    seeds_txt <- "1:100"
  }
  seeds <- tryCatch(
    eval(parse(text = seeds_txt)),
    error = function(e) {
      msg_error(paste(
        "Invalid TRACEBIND_MITO_FDR_SEEDS (must be valid R, e.g. 1:100):",
        seeds_txt
      ))
      quit(status = 1L)
    }
  )
  region_i <- as.integer(Sys.getenv("TRACEBIND_MITO_FDR_REGION", "11"))
  msg_info(paste("mito_fdr region index i =", region_i))
  msg_info(paste("seeds length:", length(seeds)))
  avg_ins <- c(seq(0.1, 5, 0.1), seq(5.5, 40, 0.5))
  logp <- mito_fdr_fixed(
    mito_counts = mito_counts,
    mito_bias = mito_bias,
    mito_regions = mito_regions,
    i = region_i,
    seeds = seeds,
    average_insertions = avg_ins,
    model = "binomial",
    alpha = 0.05,
    nCore = ncores_tracebind
  )
  utils::write.table(logp, file.path(results_dir, "logp_threshold.txt"),
    quote = FALSE, row.names = FALSE, sep = "\t"
  )
  tracebind_step_end(tb_st9, 0L)
  msg_done("Step 9 finished — logp_threshold.txt written")
}
msg_blank()

## ---------------------------------------------------------------------------
## Step 10 — get_bias on nuclear peaks
## ---------------------------------------------------------------------------
msg_step("10 — Predict Tn5 bias on peak regions (get_bias)")
tb_st10 <- tracebind_step_start("10")
msg_info("Using get_bias_from_fa (REF FASTA) — no BSgenome.Hsapiens.UCSC.hg38 download")
setwd(peaks_dir)
unlink("args.txt", force = TRUE)
unlink(Sys.glob(file.path(peaks_dir, "*regionSeqs.txt")), force = TRUE)
unlink(Sys.glob(file.path(peaks_dir, "*pred_bias.txt")), force = TRUE)
unlink(Sys.glob(file.path(peaks_dir, "*chunked_bias_pred")), recursive = TRUE, force = TRUE)
get_bias_from_fa(
  regions_peak,
  fa = fa,
  model_path = paste0(shared_dir, .Platform$file.sep),
  model_use = finetuned_name,
  save_path = file.path(peaks_dir, "peaks_ft_"),
  nCores = ncores_tracebind,
  chunkSize = 2000L
)
setwd(owd)
peak_pred <- as.matrix(utils::read.table(file.path(peaks_dir, "peaks_ft_pred_bias.txt")))
tracebind_step_end(tb_st10, 0L)
msg_done("Step 10 finished — peak bias matrix ready")
msg_blank()

## tracebind::get_bias sets every peak width to max(width) internally; footprinting must use the same coordinates.
wmax_peak <- max(regions_peak$end - regions_peak$start + 1L)
regions_fp <- regions_peak
regions_fp$end <- regions_fp$start + wmax_peak - 1L
msg_info(paste("Peak width after get_bias stretch (max width):", wmax_peak))

## ---------------------------------------------------------------------------
## Step 11 — get_count on peaks
## ---------------------------------------------------------------------------
msg_step("11 — Per-base counts on peaks (get_count)")
tb_st11 <- tracebind_step_start("11")
peak_counts <- tracebind::get_count(
  frags_path = frag_gz,
  regionsBed = regions_fp,
  barcodeGroups = barcode_groups_arg,
  chunkSize = 2000L,
  nCores = ncores_tracebind,
  pairedEnd = paired_end_mode,
  startsAre0based = TRUE
)
saveRDS(peak_counts, file.path(peaks_dir, "peak_counts.rds"))
tracebind_step_end(tb_st11, 0L)
msg_done("Step 11 finished — peak counts saved")
msg_blank()

## ---------------------------------------------------------------------------
## Step 12 — Footprints per peak
## ---------------------------------------------------------------------------
msg_step("12 — NB footprinting and binding sites (binding_sites_pval)")
tb_st12 <- tracebind_step_start("12")
n_peaks_fp <- nrow(regions_fp)
## NB_footprintings inner pbmcmapply can fail on small regions with nCores > 1; keep nCores=1 per peak.
## Parallelize across peaks with PSOCK (separate R processes). Fork/mclapply after TensorFlow in-session breaks.
tracebind_default_step12_workers <- function() {
  as.integer(min(4L, ncores_tracebind))
}

step12_workers <- if (Sys.getenv("TRACEBIND_STEP12_SERIAL", "") == "1") {
  1L
} else {
  wenv <- trimws(Sys.getenv("TRACEBIND_STEP12_WORKERS", ""))
  if (nzchar(wenv)) {
    nw <- suppressWarnings(as.integer(wenv))
    if (is.na(nw) || nw < 1L) {
      msg_error("TRACEBIND_STEP12_WORKERS must be a positive integer if set")
      quit(status = 1L)
    }
    as.integer(min(nw, ncores_tracebind))
  } else {
    tracebind_default_step12_workers()
  }
}
msg_info(paste0(
  "Step 12: workers=", step12_workers, " (peaks=", n_peaks_fp,
  ", THREADS=", threads, "); TRACEBIND_STEP12_SERIAL=1 serial; TRACEBIND_STEP12_WORKERS overrides worker count"
))

## tracebind::binding_sites_pval uses t(pm) %>% as.data.frame() %>% pivot_longer(...).
## Duplicate rownames/colnames on NB_footprintings$pval break tidyr (e.g. "differing number of rows").
## This version builds the same long table by index (column-major as as.vector(pm)), preserving
## numeric position/width semantics without relying on unique dimnames.
tracebind_binding_sites_pval_robust <- function(
    p_value_matrix,
    smoothed = FALSE,
    pval_threshold = 0.1,
    width_threshold = 10L
) {
  remove_intersection <- getFromNamespace("remove_intersection", "tracebind")
  pm <- as.matrix(p_value_matrix)
  storage.mode(pm) <- "double"
  pm[!is.finite(pm)] <- 1
  nr <- nrow(pm)
  nc <- ncol(pm)
  if (nr < 1L || nc < 1L) {
    return(data.frame(
      width = numeric(0), position = numeric(0), minus_log_p_value = numeric(0),
      stringsAsFactors = FALSE
    ))
  }
  pos <- if (is.null(rownames(pm))) {
    as.numeric(seq_len(nr))
  } else {
    suppressWarnings(as.numeric(rownames(pm)))
  }
  wid <- if (is.null(colnames(pm))) {
    as.numeric(seq_len(nc))
  } else {
    suppressWarnings(as.numeric(colnames(pm)))
  }
  if (length(pos) != nr || any(is.na(pos))) pos <- as.numeric(seq_len(nr))
  if (length(wid) != nc || any(is.na(wid))) wid <- as.numeric(seq_len(nc))
  log_p_value <- -log10(pm)
  if (smoothed) {
    log_p_value <- apply(log_p_value, 2L, caTools::runmax, 5L)
    log_p_value <- apply(log_p_value, 2L, pracma::conv, 5L)
    log_p_value <- log_p_value / (2 * 5)
  }
  start <- min(pos)
  end <- max(pos)
  vals <- as.vector(log_p_value)
  log_p_df <- data.frame(
    width = rep(wid, each = nr),
    position = rep(pos, times = nc),
    minus_log_p_value = vals,
    stringsAsFactors = FALSE
  )
  sel0 <- (
    log_p_df$minus_log_p_value >= -log10(pval_threshold) & log_p_df$width >= width_threshold &
      log_p_df$position >= start + log_p_df$width / 2 + 50 &
      log_p_df$position <= end - log_p_df$width / 2 - 50
  )
  sel0 <- !is.na(sel0) & sel0
  multiscale_data <- log_p_df[sel0, , drop = FALSE]
  binding_sites <- data.frame(matrix(ncol = 3L, nrow = 0L))
  colnames(binding_sites) <- c("width", "position", "minus_log_p_value")
  while (nrow(multiscale_data) > 0L) {
    candidate <- multiscale_data[which.max(multiscale_data$minus_log_p_value), , drop = FALSE]
    binding_sites <- base::rbind(
      binding_sites,
      as.data.frame(candidate, stringsAsFactors = FALSE)
    )
    ## tracebind::remove_intersection expects first arg with [1]=width, [2]=position; apply(..., 1)
    ## can pass named rows in an order dplyr/tibble may not match — use explicit c(width, position, ...).
    keep <- vapply(
      seq_len(nrow(multiscale_data)),
      function(ri) {
        row <- multiscale_data[ri, , drop = TRUE]
        remove_intersection(
          c(
            as.numeric(row[["width"]]),
            as.numeric(row[["position"]]),
            as.numeric(row[["minus_log_p_value"]])
          ),
          binding_sites
        )
      },
      FUN.VALUE = logical(1L)
    )
    keep <- !is.na(keep) & keep
    multiscale_data <- multiscale_data[keep, , drop = FALSE]
  }
  binding_sites
}

## NB_footprintings assigns rownames with format(min(pos):max(pos)); nrow(pval) must equal length(start:end).
## get_bardata builds data.frame(position, Tn5Insertion, pred_bias). If length(bias) != length(insertions),
## R recycles the shorter column — position gets repeated (e.g. 4240 rows vs 4182 unique coords → .err).
## Fix: align bias length to peak width before get_bardata; then rebuild rows on regions_fp's genomic span.
tracebind_normalize_bardata_for_nb <- function(bd, regions_fp, i) {
  if (is.null(bd) || nrow(bd) < 1L) {
    return(bd)
  }
  st <- as.integer(regions_fp$start[i])
  en <- as.integer(regions_fp$end[i])
  full <- seq.int(st, en)
  bd <- bd[order(bd$position), , drop = FALSE]
  if (any(duplicated(bd$position))) {
    upos <- sort(unique(bd$position))
    ins <- vapply(upos, function(p) sum(bd$Tn5Insertion[bd$position == p], na.rm = TRUE), numeric(1))
    pbi <- vapply(upos, function(p) mean(bd$pred_bias[bd$position == p], na.rm = TRUE), numeric(1))
    bd <- data.frame(
      position = upos,
      Tn5Insertion = ins,
      pred_bias = pbi,
      stringsAsFactors = FALSE
    )
  }
  m <- match(full, bd$position)
  Tn5 <- ifelse(is.na(m), 0, bd$Tn5Insertion[m])
  pb <- ifelse(is.na(m), 1e-10, bd$pred_bias[m])
  data.frame(
    position = as.numeric(full),
    Tn5Insertion = as.numeric(Tn5),
    pred_bias = as.numeric(pb),
    stringsAsFactors = FALSE
  )
}

tracebind_one_peak_fp <- function(i) {
  if (i == 1L || i %% 1000L == 0L || i == n_peaks_fp) {
    cat(paste0("[R TraceBIND] [Info] Step 12 peak ", i, " / ", n_peaks_fp, "\n"))
  }
  empty_peak_fp <- function() {
    list(
      binding_sites = data.frame(
        width = numeric(0), position = numeric(0), minus_log_p_value = numeric(0),
        stringsAsFactors = FALSE
      ),
      pval = matrix(numeric(0), nrow = 0L, ncol = 0L),
      effect_size = matrix(numeric(0), nrow = 0L, ncol = 0L)
    )
  }
  gids <- unique(peak_counts[[i]]$group)
  wi <- as.integer(regions_fp$end[i] - regions_fp$start[i] + 1L)
  bias_row <- as.numeric(peak_pred[i, seq_len(ncol(peak_pred))])
  if (length(bias_row) < wi) {
    bias_row <- c(bias_row, rep(1e-10, wi - length(bias_row)))
  } else if (length(bias_row) > wi) {
    bias_row <- bias_row[seq_len(wi)]
  }
  bardata <- tracebind::get_bardata(
    counts = peak_counts,
    regionsBed = regions_fp,
    bias = bias_row,
    i = i,
    groupIDs = gids
  )
  bardata <- tracebind_normalize_bardata_for_nb(bardata, regions_fp, i)
  if (is.null(bardata) || nrow(bardata) < 1L) {
    return(empty_peak_fp())
  }
  bardata$Tn5Insertion[is.na(bardata$Tn5Insertion)] <- 0
  bardata$pred_bias[!is.finite(bardata$pred_bias) | is.na(bardata$pred_bias)] <- 1e-10
  fp <- tryCatch(
    tracebind::NB_footprintings(
      Tn5Insertion = bardata$Tn5Insertion,
      pred_bias = bardata$pred_bias,
      positions = bardata$position,
      p.adjust.method = "BH",
      nCores = 1L
    ),
    error = function(e) NULL
  )
  if (is.null(fp)) {
    return(empty_peak_fp())
  }
  fp$pval <- as.matrix(fp$pval)
  storage.mode(fp$pval) <- "double"
  fp$pval[!is.finite(fp$pval)] <- 1
  fp$effect_size <- as.matrix(fp$effect_size)
  storage.mode(fp$effect_size) <- "double"
  fp$effect_size[!is.finite(fp$effect_size)] <- 0
  bs <- tracebind_binding_sites_pval_robust(
    fp$pval,
    smoothed = FALSE,
    pval_threshold = 0.1,
    width_threshold = 10L
  )
  if (nrow(bs) > 0L) {
    bs$peak_index <- i
    bs$chr <- regions_fp$chr[i]
  }
  list(binding_sites = bs, pval = fp$pval, effect_size = fp$effect_size)
}

idx_peaks <- seq_len(n_peaks_fp)
if (n_peaks_fp < 1L) {
  footprint_list <- list()
} else if (step12_workers == 1L) {
  footprint_list <- vector("list", n_peaks_fp)
  for (i in idx_peaks) {
    msg_info(paste("Peak", i, "/", n_peaks_fp))
    footprint_list[[i]] <- tracebind_one_peak_fp(i)
  }
} else {
  footprint_list <- local({
    cl <- parallel::makeCluster(step12_workers, type = "PSOCK", outfile = "")
    on.exit(parallel::stopCluster(cl), add = TRUE)
    suppressPackageStartupMessages(
      parallel::clusterEvalQ(cl, {
        ## One process per peak; avoid each worker also spawning THREADS BLAS/TF threads (N×T oversubscription).
        Sys.setenv(
          OMP_NUM_THREADS = "1",
          MKL_NUM_THREADS = "1",
          OPENBLAS_NUM_THREADS = "1",
          NUMEXPR_NUM_THREADS = "1",
          TF_NUM_INTRAOP_PARALLELISM = "1",
          TF_NUM_INTEROP_PARALLELISM = "1"
        )
        library(tracebind)
        library(dplyr) ## NB_footprintings / tracebind internals use %>%
      })
    )
    parallel::clusterExport(
      cl,
      c(
        "peak_counts", "regions_fp", "peak_pred", "n_peaks_fp",
        "tracebind_binding_sites_pval_robust", "tracebind_normalize_bardata_for_nb",
        "tracebind_one_peak_fp"
      ),
      envir = .GlobalEnv
    )
    parallel::parLapplyLB(cl, idx_peaks, tracebind_one_peak_fp)
  })
}
saveRDS(footprint_list, file.path(results_dir, "footprints_per_peak.rds"))

## Aggregate BED (best-effort)
bed_lines <- list()
for (i in seq_along(footprint_list)) {
  bs <- footprint_list[[i]]$binding_sites
  if (!is.null(bs) && nrow(bs) > 0L) {
    ch <- regions_fp$chr[i]
    for (j in seq_len(nrow(bs))) {
      w <- bs$width[j]
      pos <- bs$position[j]
      s1 <- as.integer(pos - w / 2)
      e1 <- as.integer(pos + w / 2)
      bed_lines[[length(bed_lines) + 1L]] <- paste(ch, s1, e1, paste0("peak", i, "_fp", j), sep = "\t")
    }
  }
}
if (length(bed_lines) > 0L) {
  writeLines(unlist(bed_lines), file.path(results_dir, "footprints.bed"))
}
tracebind_step_end(tb_st12, 0L)
msg_done("Step 12 finished — footprints written to results/")
msg_blank()

msg_step("Pipeline complete")
msg_info(paste0("Main outputs under: ", results_dir))
msg_info(paste("Full step metrics:", metrics_tsv))
msg_done("All steps finished successfully")

## After all work: exit without running .Last(). Otherwise reticulate / TensorFlow shutdown
## can rarely emit a spurious parse error on stderr (e.g. "unexpected symbol in \"utputs under\"")
## and exit 1 even when the pipeline already printed success above.
if (exists("fa", inherits = FALSE)) {
  try(suppressWarnings(close(fa)), silent = TRUE)
}
quit(save = "no", status = 0L, runLast = FALSE)
