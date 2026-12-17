#!/usr/bin/env Rscript
# MILLIPEDE per-TF caller. Default is the paper's completely unsupervised M2
# (Luo & Hartemink 2013): proximal bins +1, site/distal −1, PWM +1, intercept 0.
# Supervised glm remains available as mode=supervised (benchmark used M5 before).
#
# Site sets:
#   unsupervised — score *.all.matrix (FIMO ∩ peaks, no ChIP / no hold-out);
#                  legacy train+test concat still accepted
#   supervised   — fit on train, write predictions for test only (hold-out)
#
#   millipede millipede_driver.R <data_dir> <celltype> <TF> <out_dir> [bin_type] [mode]

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 4) {
  stop("usage: millipede_driver.R <data_dir> <celltype> <TF> <out_dir> [bin_type] [mode]")
}

data_dir <- normalizePath(args[1], mustWork = TRUE)
celltype <- args[2]
TF <- args[3]
out_dir <- args[4]
bin_type <- ifelse(length(args) >= 5 && nzchar(args[5]), args[5], "M2")
mode <- ifelse(length(args) >= 6 && nzchar(args[6]), tolower(args[6]), "unsupervised")
if (!mode %in% c("unsupervised", "supervised", "transfer")) {
  stop("mode must be unsupervised, supervised, or transfer")
}
if (mode == "transfer") {
  mode <- "supervised"
}

dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)
out_dir <- normalizePath(out_dir, mustWork = TRUE)
prefix <- file.path(data_dir, paste(celltype, TF, sep = "."))

read_matrix <- function(path) as.matrix(read.table(path, header = FALSE))
read_vector <- function(path) as.numeric(read.table(path, header = FALSE)[, 1])

safe_bin <- function(mat, bin_type) {
  mat <- as.matrix(mat)
  if (nrow(mat) == 0L) stop("empty cut matrix")
  if (nrow(mat) == 1L) {
    out <- bin_data(rbind(mat, mat), bin_type)
    if (is.null(dim(out))) {
      out <- matrix(out, nrow = 2)
    }
    return(out[1, , drop = FALSE])
  }
  bin_data(mat, bin_type)
}

paper_bin_signs <- function(n_bins, bin_type) {
  bt <- toupper(bin_type)
  if (bt == "M2") {
    if (n_bins != 2L) stop(sprintf("M2 expected 2 bins, got %d", n_bins))
    return(c(1, 1))
  }
  if (bt == "M5") {
    if (n_bins != 5L) stop(sprintf("M5 expected 5 bins, got %d", n_bins))
    return(c(-1, 1, -1, 1, -1))
  }
  if (bt == "M3") {
    if (n_bins != 3L) stop(sprintf("M3 expected 3 bins, got %d", n_bins))
    return(c(1, -1, 1))
  }
  stop("unsupervised signs only defined for M2/M3/M5")
}

read_split <- function(split) {
  mat_path <- paste0(prefix, ".", split, ".matrix")
  if (!file.exists(mat_path)) {
    return(NULL)
  }
  list(
    data = safe_bin(read_matrix(mat_path), bin_type),
    pwm = read_vector(paste0(prefix, ".", split, ".pwm_scores")),
    labels = read_vector(paste0(prefix, ".", split, ".labels"))
  )
}

split_all <- read_split("all")
split_train <- read_split("train")
split_test <- read_split("test")
if (mode == "supervised") {
  if (is.null(split_train) || is.null(split_test)) {
    stop(paste0("supervised mode needs ", prefix, ".train.matrix and .test.matrix"))
  }
} else if (is.null(split_all) && is.null(split_test) && is.null(split_train)) {
  stop(paste0("missing ", prefix, ".all.matrix (or legacy train/test matrices)"))
}

probe <- if (mode == "supervised") {
  split_train$data
} else if (!is.null(split_all)) {
  split_all$data
} else if (!is.null(split_train)) {
  split_train$data
} else {
  split_test$data
}
n_bins <- ncol(as.matrix(probe))
bin_names <- colnames(as.matrix(probe))
if (is.null(bin_names) || !any(nzchar(bin_names))) {
  bin_names <- paste0("bin", seq_len(n_bins))
}

train_wall <- 0
model_file <- ""
coef_terms <- c("(Intercept)", "specificity", bin_names)
coef_vals <- c(0, 1, paper_bin_signs(n_bins, bin_type))
n_train <- if (is.null(split_train)) 0L else length(split_train$labels)
n_test <- if (is.null(split_test)) 0L else length(split_test$labels)
n_all <- if (is.null(split_all)) 0L else length(split_all$labels)

t_call <- system.time({
  if (mode == "supervised") {
    fit <- millipede(
      split_train$data, split_test$data,
      split_train$pwm, split_test$pwm,
      split_train$labels
    )
    prob <- as.numeric(fit$prob)
    labels_out <- split_test$labels
    model_milli <- fit$model
    model_file <- file.path(out_dir, paste(celltype, TF, bin_type, "model.RData", sep = "."))
    save(model_milli, file = model_file)
    cf <- coef(model_milli)
    coef_terms <- names(cf)
    if (is.null(coef_terms)) coef_terms <- paste0("b", seq_along(cf) - 1L)
    coef_vals <- as.numeric(cf)
  } else if (!is.null(split_all)) {
    labels_out <- split_all$labels
    prob <- as.numeric(millipede_unsupervised(
      split_all$data,
      split_all$pwm,
      weights_data = paper_bin_signs(n_bins, bin_type),
      weights_specificity = 1,
      weights_intercept = 0
    ))
  } else {
    # Legacy unsupervised: score train then test matrices.
    data_all <- if (is.null(split_train)) {
      split_test$data
    } else if (is.null(split_test)) {
      split_train$data
    } else {
      rbind(split_train$data, split_test$data)
    }
    pwm_all <- if (is.null(split_train)) {
      split_test$pwm
    } else if (is.null(split_test)) {
      split_train$pwm
    } else {
      c(split_train$pwm, split_test$pwm)
    }
    labels_out <- if (is.null(split_train)) {
      split_test$labels
    } else if (is.null(split_test)) {
      split_train$labels
    } else {
      c(split_train$labels, split_test$labels)
    }
    prob <- as.numeric(millipede_unsupervised(
      data_all,
      pwm_all,
      weights_data = paper_bin_signs(n_bins, bin_type),
      weights_specificity = 1,
      weights_intercept = 0
    ))
  }
})
train_wall <- unname(t_call[["elapsed"]])

write.table(
  data.frame(term = coef_terms, coefficient = as.numeric(coef_vals), stringsAsFactors = FALSE),
  file = file.path(out_dir, paste(celltype, TF, bin_type, mode, "coefficients.tsv", sep = ".")),
  sep = "\t", quote = FALSE, row.names = FALSE
)

pred_tsv <- file.path(out_dir, paste(celltype, TF, "predictions.tsv", sep = "."))
write.table(
  data.frame(label = labels_out, probability = prob),
  file = pred_tsv, sep = "\t", quote = FALSE, row.names = FALSE, col.names = TRUE
)

meta <- list(
  tf = TF,
  celltype = celltype,
  bin_type = bin_type,
  mode = mode,
  n_train = n_train,
  n_test = n_test,
  n_all = n_all,
  n_scored = length(labels_out),
  n_positive = sum(labels_out == 1),
  n_negative = sum(labels_out == 0),
  train_wall_sec = train_wall,
  predictions_tsv = pred_tsv,
  model_file = model_file
)
writeLines(
  paste0("{\n", paste(sprintf('  "%s": %s', names(meta),
    ifelse(sapply(meta, is.character), sprintf('"%s"', meta), sprintf("%s", meta))),
    collapse = ",\n"), "\n}"),
  file.path(out_dir, paste(celltype, TF, "millipede_meta.json", sep = "."))
)

message(sprintf(
  "[%s] MILLIPEDE %s wrote %d predictions (%d all / %d train / %d test, %d pos / %d neg), bin=%s, wall %.1f s",
  TF, mode, length(labels_out), n_all, n_train, n_test,
  sum(labels_out == 1), sum(labels_out == 0),
  bin_type, train_wall
))
