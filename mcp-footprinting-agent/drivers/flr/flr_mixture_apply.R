#!/usr/bin/env Rscript
# Apply a previously fitted FLR mixture model to cut counts from a new BAM.

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 2L) {
  cat("Usage: Rscript flr_mixture_apply.R <work_dir> <model.rds>\n", file = stderr())
  quit(status = 2)
}

work_dir <- normalizePath(args[[1]], mustWork = TRUE)
model_path <- normalizePath(args[[2]], mustWork = TRUE)
setwd(work_dir)

fail <- function(...) {
  msg <- paste(..., collapse = " ")
  writeLines(gsub("[\t\r\n]", " ", msg), "flr_failure_reason.txt")
  cat(msg, "\n", file = stderr())
  quit(status = 6)
}

Cuts <- as.matrix(read.table("cuts.tsv", header = FALSE, sep = "\t"))
meta <- read.table(
  "motif_meta.tsv", header = TRUE, sep = "\t", stringsAsFactors = FALSE,
  check.names = FALSE
)
fit <- readRDS(model_path)
theta <- fit$par$theta
background_index <- as.integer(fit$par$UI)

if (is.null(theta) || !is.matrix(theta)) fail("Pretrained model has no par$theta:", model_path)
if (nrow(Cuts) != nrow(meta)) fail("Cut/meta row mismatch")
if (ncol(Cuts) != ncol(theta)) {
  fail("Model/cut width mismatch:", ncol(theta), "!=", ncol(Cuts), model_path)
}
if (length(background_index) != 1L || is.na(background_index) ||
    background_index < 1L || background_index > nrow(theta)) {
  fail("Invalid pretrained background component par$UI:", model_path)
}
if (any(!is.finite(rowSums(theta))) || any(rowSums(theta) <= 0)) {
  fail("Pretrained model contains an invalid component distribution:", model_path)
}

# Match MultMMixture_Full exactly, including dmultinom's probability-vector
# normalization and its floating-point underflow behavior.
likelihood <- matrix(0, nrow = nrow(Cuts), ncol = nrow(theta))
for (component in seq_len(nrow(theta))) {
  likelihood[, component] <- apply(
    Cuts, 1L, dmultinom, prob = theta[component, ]
  )
}
posterior <- likelihood / rowSums(likelihood)
footprint_components <- setdiff(seq_len(nrow(theta)), background_index)
footprint_posterior <- rowSums(posterior[, footprint_components, drop = FALSE])
background_posterior <- posterior[, background_index]
ratio <- footprint_posterior / background_posterior
ratio[ratio == Inf] <- .Machine$double.xmax
ratio[ratio == -Inf] <- .Machine$double.xmin
llr <- log(ratio)

out <- data.frame(
  motif_id = meta$motif_id,
  sequence_name = meta$sequence_name,
  motif_start = meta$motif_start,
  motif_end = meta$motif_end,
  strand = meta$strand,
  score_fimo = meta$score_fimo,
  llr = as.numeric(llr),
  posterior_z = as.numeric(footprint_posterior),
  stringsAsFactors = FALSE
)
write.table(out, "flr_motif_scores.tsv", sep = "\t", quote = FALSE, row.names = FALSE)
writeLines(model_path, "flr_pretrained_model_source.txt")
cat("[Done] Applied pretrained FLR model:", model_path, "\n")
