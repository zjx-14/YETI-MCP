#!/usr/bin/env Rscript
# SuSiE fine-mapping from summary statistics + LD matrix (susie_rss).
# Called from utils/finemapping.py inside biotools_docker.sif.

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 4) {
  cat(
    "Usage: susie_rss.R <zscore.tsv> <ld.matrix.ld> <n> <out_prefix> [L] [coverage] [estimate_residual_variance] [max_iter] [refine]\n",
    file = stderr()
  )
  quit(status = 1)
}

z_path <- args[[1]]
ld_path <- args[[2]]
n <- as.numeric(args[[3]])
out_prefix <- args[[4]]
L <- if (length(args) >= 5) as.integer(args[[5]]) else 10L
coverage <- if (length(args) >= 6) as.numeric(args[[6]]) else 0.95
estimate_residual_variance <- if (length(args) >= 7) {
  toupper(args[[7]]) %in% c("TRUE", "T", "1", "YES")
} else {
  FALSE
}
max_iter <- if (length(args) >= 8) as.integer(args[[8]]) else 1000L
refine <- if (length(args) >= 9) {
  toupper(args[[9]]) %in% c("TRUE", "T", "1", "YES")
} else {
  TRUE
}

suppressPackageStartupMessages(library(susieR))

z_df <- read.table(z_path, header = TRUE, sep = "\t", stringsAsFactors = FALSE)
if (!("z" %in% colnames(z_df))) {
  stop("zscore.tsv must contain column 'z'")
}
z <- as.numeric(z_df$z)
if (any(is.na(z))) {
  stop("NA values in z-scores")
}

ld_table <- read.table(ld_path, header = FALSE, sep = "")
ld <- as.matrix(ld_table)
mode(ld) <- "numeric"
if (nrow(ld) != ncol(ld)) {
  ld <- as.matrix(ld_table[, -1, drop = FALSE])
  mode(ld) <- "numeric"
}

if (nrow(ld) != ncol(ld)) {
  stop("LD matrix is not square")
}
if (length(z) != nrow(ld)) {
  stop(sprintf("z length (%d) != LD dim (%d)", length(z), nrow(ld)))
}

fitted <- susie_rss(
  z = z,
  R = ld,
  n = n,
  L = L,
  coverage = coverage,
  estimate_residual_variance = estimate_residual_variance,
  max_iter = max_iter,
  refine = refine
)

pip <- if (exists("susie_pip", where = asNamespace("susieR"), inherits = FALSE)) {
  susie_pip(fitted)
} else {
  susie_get_pip(fitted)
}

cs_df <- summary(fitted)$cs

snp_ids <- if ("snp" %in% colnames(z_df)) z_df$snp else rownames(ld)
out_pip <- data.frame(
  snp = snp_ids,
  pip = as.numeric(pip),
  stringsAsFactors = FALSE
)
write.table(
  out_pip,
  file = paste0(out_prefix, "_pip.tsv"),
  sep = "\t",
  quote = FALSE,
  row.names = FALSE
)

cs_lines <- character(0)
if (!is.null(cs_df) && NROW(cs_df) > 0) {
  for (i in seq_len(NROW(cs_df))) {
    vars_raw <- as.character(cs_df$variable[i])
    idx_parts <- unlist(strsplit(vars_raw, ",", fixed = TRUE))
    snp_names <- vapply(
      trimws(idx_parts),
      function(x) {
        if (grepl("^[0-9]+$", x)) snp_ids[as.integer(x)] else x
      },
      character(1)
    )
    vars <- paste(snp_names, collapse = ",")
    cs_lines <- c(
      cs_lines,
      paste(
        cs_df$cs[i],
        cs_df$cs_log10bf[i],
        cs_df$cs_avg_r2[i],
        cs_df$cs_min_r2[i],
        vars,
        sep = "\t"
      )
    )
  }
}
writeLines(
  c("cs\tcs_log10bf\tcs_avg_r2\tcs_min_r2\tvariable", cs_lines),
  con = paste0(out_prefix, "_cs.tsv")
)

saveRDS(fitted, file = paste0(out_prefix, "_susie.rds"))

cat("SUSIE_OK\n")
