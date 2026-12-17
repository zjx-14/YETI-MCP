#!/usr/bin/env Rscript
# Run g-chromVAR computeWeightedDeviations for one trait (biotools).
# Usage: run_gchromvar_trait.R <counts_rds> <pip_bed> <out_prefix> [pip_colidx]

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 3) {
  stop("Usage: run_gchromvar_trait.R <counts_rds> <pip_bed> <out_prefix> [pip_colidx]")
}

counts_rds <- args[[1]]
pip_bed <- args[[2]]
out_prefix <- args[[3]]
pip_colidx <- if (length(args) >= 4) as.integer(args[[4]]) else 5L

if (!file.exists(counts_rds)) stop("counts RDS missing: ", counts_rds)
if (!file.exists(pip_bed)) stop("PIP BED missing: ", pip_bed)

suppressPackageStartupMessages({
  library(chromVAR)
  library(gchromVAR)
  library(BiocParallel)
  library(SummarizedExperiment)
})

BiocParallel::register(BiocParallel::SerialParam())

counts_se <- readRDS(counts_rds)
mat <- assay(counts_se, "counts")
mat[is.na(mat) | is.infinite(mat)] <- 0
assay(counts_se, "counts") <- mat

sanitize_rowdata <- function(se) {
  rd <- as.data.frame(rowData(se))
  if (ncol(rd) == 0) {
    return(se)
  }
  for (j in seq_len(ncol(rd))) {
    if (is.numeric(rd[[j]])) {
      v <- rd[[j]]
      v[is.na(v) | is.infinite(v)] <- 0
      rd[[j]] <- v
    }
  }
  rowData(se) <- DataFrame(rd)
  se
}
counts_se <- sanitize_rowdata(counts_se)
mat <- assay(counts_se, "counts")
peak_keep <- rowSums(mat) > 0
if (!all(peak_keep)) {
  counts_se <- counts_se[peak_keep, ]
}
if (nrow(counts_se) == 0) {
  stop("counts matrix has no peaks with signal: ", counts_rds)
}
peaks <- rowRanges(counts_se)

pip_se <- importBedScore(
  peaks,
  pip_bed,
  colidx = pip_colidx,
  FUN = max,
  default.val = 0
)

dev <- computeWeightedDeviations(counts_se, pip_se)
z <- assay(dev, "z")
dev_mat <- assay(dev, "deviations")

# Single trait column; rows = cell types in colnames(z)
cell_types <- colnames(z)
z_vec <- as.numeric(z[1, ])
dev_vec <- as.numeric(dev_mat[1, ])
names(z_vec) <- cell_types
names(dev_vec) <- cell_types

out_z <- paste0(out_prefix, "_z.tsv")
out_dev <- paste0(out_prefix, "_dev.tsv")

write.table(
  data.frame(cell_type = cell_types, z = z_vec, stringsAsFactors = FALSE),
  file = out_z,
  sep = "\t",
  quote = FALSE,
  row.names = FALSE
)
write.table(
  data.frame(cell_type = cell_types, deviation = dev_vec, stringsAsFactors = FALSE),
  file = out_dev,
  sep = "\t",
  quote = FALSE,
  row.names = FALSE
)

cat("GCHROMVAR_TRAIT_OK\n")
