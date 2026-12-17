#!/usr/bin/env Rscript
# Thin FLR fit step: reads Python-prepared tables in work_dir, sources MixtureModel.r, runs MultMMixture_Full.
# Usage: Rscript flr_mixture_fit.R <work_dir>

suppressPackageStartupMessages({
  library(mixtools)
  library(gtools)
  # MixtureModel.r: IntersectBeds() uses GRanges / IRanges / findOverlaps (same as host_common R preflight).
  library(GenomicRanges)
  library(IRanges)
})

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 1) {
  cat("Usage: Rscript flr_mixture_fit.R <work_dir>\n", file = stderr())
  quit(status = 2)
}

work_dir <- args[[1]]
setwd(work_dir)

flr_write_failure_reason <- function(...) {
  msg <- paste(unlist(list(...)), collapse = " ")
  msg <- gsub("[\t\r\n]", " ", msg)
  writeLines(msg, "flr_failure_reason.txt")
}

mixture_r <- Sys.getenv("FLR_MIXTUREMODEL_R", "")
seq_bias_src <- Sys.getenv("FLR_SEQBIAS_TXT", "")
rebuild_pl_src <- Sys.getenv("FLR_REBUILD_PL", "")

if (!nzchar(mixture_r) || !file.exists(mixture_r)) {
  flr_write_failure_reason("FLR_MIXTUREMODEL_R missing or not found: ", mixture_r)
  quit(status = 4)
}
if (!file.copy(mixture_r, "MixtureModel.r", overwrite = TRUE)) {
  flr_write_failure_reason("file.copy MixtureModel.r failed")
  quit(status = 4)
}
if (nzchar(seq_bias_src) && file.exists(seq_bias_src)) {
  invisible(file.copy(seq_bias_src, "SeqBias.txt", overwrite = TRUE))
}
if (nzchar(rebuild_pl_src) && file.exists(rebuild_pl_src)) {
  invisible(file.copy(rebuild_pl_src, "RebuildSignal.pl", overwrite = TRUE))
}

source("MixtureModel.r")

padlen <- as.integer(readLines("padlen.txt", warn = FALSE)[[1]])
if (is.na(padlen) || padlen < 1L) {
  padlen <- 25L
}

TF_Bed <- read.table("tf_bed.tsv", header = FALSE, sep = "\t", stringsAsFactors = FALSE, col.names = c("chr", "start", "end"))
peakbed_use <- read.table("peakbed.tsv", header = FALSE, sep = "\t", stringsAsFactors = FALSE, col.names = c("chr", "start", "end"))
Cuts <- as.matrix(read.table("cuts.tsv", header = FALSE, sep = "\t"))
meta <- read.table("motif_meta.tsv", header = TRUE, sep = "\t", stringsAsFactors = FALSE, check.names = FALSE)

if (nrow(TF_Bed) != nrow(Cuts) || nrow(TF_Bed) != nrow(meta)) {
  flr_write_failure_reason(
    "Dimension mismatch: TF_Bed=", nrow(TF_Bed), " Cuts=", nrow(Cuts), " meta=", nrow(meta)
  )
  quit(status = 5)
}

k_comp <- as.integer(Sys.getenv("FLR_COMPONENTS", "2"))
if (!(k_comp %in% c(2L, 3L))) {
  k_comp <- 2L
}
bg_mode <- Sys.getenv("FLR_BACKGROUND", "Seq")
if (bg_mode %in% c("Flat", "flat")) {
  bg_mode <- "Uniform"
}
if (!bg_mode %in% c("Seq", "Uniform")) {
  bg_mode <- "Seq"
}
fixed_bg <- Sys.getenv("FLR_FIXED_BG", "T")
fixed_lgl <- fixed_bg %in% c("1", "T", "TRUE", "true")
bg_use <- if (bg_mode == "Seq") "Seq" else "Uniform"
fasta_name <- if (bg_use == "Seq") file.path(work_dir, "fasta.fa") else ""

res <- tryCatch(
  suppressWarnings(
    MultMMixture_Full(
      TF_Bed = TF_Bed,
      Cuts = Cuts,
      peakbed = peakbed_use,
      Plot = FALSE,
      PadLen = padlen,
      Collapse = TRUE,
      k = k_comp,
      ReturnPar = TRUE,
      Fixed = fixed_lgl,
      Background = bg_use,
      FastaName = fasta_name
    )
  ),
  error = function(e) {
    flr_write_failure_reason("MultMMixture_Full: ", conditionMessage(e))
    NULL
  }
)

if (is.null(res)) {
  if (!file.exists("flr_failure_reason.txt")) {
    flr_write_failure_reason("MultMMixture_Full returned NULL")
  }
  quit(status = 6)
}

llr <- res$llr
z <- res$z
df_out <- data.frame(
  motif_id = meta$motif_id,
  sequence_name = meta$sequence_name,
  motif_start = meta$motif_start,
  motif_end = meta$motif_end,
  strand = meta$strand,
  score_fimo = meta$score_fimo,
  llr = as.numeric(llr),
  stringsAsFactors = FALSE
)
if (!is.null(z) && length(z) == nrow(df_out)) {
  df_out$posterior_z <- as.numeric(z)
}
write.table(df_out, "flr_motif_scores.tsv", sep = "\t", quote = FALSE, row.names = FALSE)
saveRDS(res, "flr_multmmixture_result.rds")
cat("[Done] FLR mixture finished; scores: flr_motif_scores.tsv\n")
