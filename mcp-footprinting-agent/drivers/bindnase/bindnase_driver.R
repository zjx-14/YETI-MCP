#!/usr/bin/env Rscript
# Train BinDNase for one TF and write per-site probabilities.
#
# Stock BinDNase cannot feed a benchmark: predict_bindnase() returns a single AUC
# scalar and writes nothing. This driver reuses the upstream build_binning() as-is
# for training, then re-implements the prediction half so each test site gets its
# probability written out, keyed to the coordinates prepare_bindnase_data.py saved.
#
# Usage:
#   Rscript bindnase_driver.R <bindnase_src> <data_dir> <celltype> <TF> <out_dir> [model]
# Optional [model] scores these test matrices with an already-fit model
# (cross-cell). Omit it to fit <TF>.model from this data_dir.

suppressWarnings(suppressMessages(library(pROC)))

proc_hwm_kb <- function() {
  st <- tryCatch(readLines("/proc/self/status", warn = FALSE), error = function(e) character())
  line <- grep("^VmHWM:", st, value = TRUE)
  if (!length(line)) return(NA_real_)
  as.numeric(strsplit(line[[1]], "[[:space:]]+")[[1]][[2]])
}
json_num <- function(x) if (length(x) != 1 || is.na(x)) "null" else sprintf("%s", x)

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 5) {
  stop("usage: bindnase_driver.R <bindnase_src> <data_dir> <celltype> <TF> <out_dir> [model]")
}
src_dir  <- normalizePath(args[1], mustWork = TRUE)
data_dir <- normalizePath(args[2], mustWork = TRUE)
celltype <- args[3]
TF       <- args[4]
out_dir  <- args[5]

dir.create(out_dir, recursive = TRUE, showWarnings = FALSE)
out_dir <- normalizePath(out_dir, mustWork = TRUE)

for (f in c("binning.R", "bin_data_custom.R", "find_binning.R", "load_data_whole.R",
            "build_binning.R", "predict_bindnase.R")) {
  source(file.path(src_dir, f))
}

# build_binning() saves <TF>.model into the working directory.
old_wd <- getwd()
setwd(out_dir)
on.exit(setwd(old_wd), add = TRUE)

model_file <- paste(TF, ".model", sep = "")
external_model <- ""
if (length(args) >= 6 && nzchar(args[6]) && !startsWith(args[6], "{")) {
  external_model <- normalizePath(args[6], mustWork = TRUE)
}
t_train <- system.time({
  if (nzchar(external_model)) {
    if (!file.exists(model_file) || normalizePath(model_file) != external_model) {
      file.copy(external_model, model_file, overwrite = TRUE)
    }
    message(sprintf("[%s] scoring with %s", TF, external_model))
  } else if (!file.exists(model_file)) {
    message(sprintf("[%s] building model (greedy bin merging; this is the slow step)", TF))
    build_binning(TF, celltype, data_dir)
  } else {
    message(sprintf("[%s] reusing existing %s", TF, model_file))
  }
})
message(sprintf("[%s] train wall %.1f s", TF, t_train[["elapsed"]]))
train_rss_kb <- proc_hwm_kb()

as_sites_matrix <- function(x) {
  if (is.null(dim(x))) matrix(x, nrow = 1) else x
}
side_ready <- function(kind) {
  fn <- file.path(data_dir, paste(celltype, ".", TF, ".test.", kind, sep = ""))
  file.exists(fn) && file.info(fn)$size > 0
}
load_side <- function(kind) {
  fn <- file.path(data_dir, paste(celltype, ".", TF, ".test.", kind, sep = ""))
  as_sites_matrix(load_data_whole(fn))
}
load_pwm <- function(kind) {
  fn <- file.path(data_dir, paste(celltype, ".", TF, ".pwm_scores.test.", kind, sep = ""))
  as.numeric(as.matrix(read.table(fn)))
}

if (!side_ready("positive") && !side_ready("negative")) {
  train_txt <- sprintf(
    paste0(
      "{\n",
      '  "tf": "%s",\n',
      '  "celltype": "%s",\n',
      '  "role": "train",\n',
      '  "train_wall_sec": %s,\n',
      '  "train_rss_kb": %s,\n',
      '  "predict_wall_sec": null,\n',
      '  "predict_rss_kb": null\n',
      "}"
    ),
    TF, celltype,
    json_num(unname(t_train[["elapsed"]])),
    json_num(train_rss_kb)
  )
  writeLines(
    train_txt,
    file.path(out_dir, paste(celltype, ".", TF, ".bindnase_train.json", sep = ""))
  )
  message(sprintf("[%s] no test matrices; left the fitted model in %s", TF, model_file))
  quit(status = 0)
}

# ---- prediction, writing probabilities rather than a bare AUC ----
t_pred <- system.time({
  parts <- list()
  labels <- numeric(0)
  pwm <- numeric(0)
  if (side_ready("positive")) {
    pos <- load_side("positive")
    parts[[length(parts) + 1]] <- pos
    labels <- c(labels, rep(1, nrow(pos)))
    pwm <- c(pwm, load_pwm("positive"))
  }
  if (side_ready("negative")) {
    neg <- load_side("negative")
    parts[[length(parts) + 1]] <- neg
    labels <- c(labels, rep(0, nrow(neg)))
    pwm <- c(pwm, load_pwm("negative"))
  }
  label_test <- labels
  loaded <- load(model_file)
  model <- get(loaded[1])
  positions <- get(loaded[2])
  data_test <- bin_data_custom(do.call(rbind, parts), positions)
  data_test <- log2(0.1 + data_test)
  data_test <- data.frame(label = label_test, data = data_test, pwm = pwm)
  # se=TRUE: $fit exists. Without it predict() returns a numeric vector.
  predictions <- predict(model, data_test, type = "response", se = TRUE)
})

prob <- as.numeric(predictions$fit)
predict_rss_kb <- proc_hwm_kb()
auc_val <- NA_real_
if (length(unique(label_test)) > 1) {
  auc_val <- suppressMessages(as.numeric(auc(label_test, prob)))
}

# Row order matches rbind(positive, negative), which is the order
# prepare_bindnase_data.py wrote the two *.test.*.sites.bed files in.
out_tsv <- file.path(out_dir, paste(celltype, ".", TF, ".predictions.tsv", sep = ""))
write.table(
  data.frame(label = label_test, probability = prob),
  file = out_tsv, sep = "\t", quote = FALSE, row.names = FALSE, col.names = TRUE
)

meta_json <- sprintf(
  paste0(
    "{\n",
    '  "tf": "%s",\n',
    '  "celltype": "%s",\n',
    '  "role": "predict",\n',
    '  "auc": %s,\n',
    '  "n_test": %d,\n',
    '  "n_positive": %d,\n',
    '  "n_negative": %d,\n',
    '  "n_bins": %d,\n',
    '  "train_wall_sec": %s,\n',
    '  "train_rss_kb": %s,\n',
    '  "predict_wall_sec": %s,\n',
    '  "predict_rss_kb": %s,\n',
    '  "fit_in_this_process": %s,\n',
    '  "external_model": "%s"\n',
    "}"
  ),
  TF, celltype, json_num(auc_val),
  length(label_test), sum(label_test == 1), sum(label_test == 0), length(positions),
  json_num(unname(t_train[["elapsed"]])), json_num(train_rss_kb),
  json_num(unname(t_pred[["elapsed"]])), json_num(predict_rss_kb),
  if (nzchar(external_model)) "false" else "true",
  if (nzchar(external_model)) external_model else ""
)
writeLines(
  meta_json,
  file.path(out_dir, paste(celltype, ".", TF, ".bindnase_meta.json", sep = ""))
)

message(sprintf("[%s] AUC %.4f over %d test sites (%d pos / %d neg), %d bins, predict %.1f s",
                TF, auc_val, length(label_test), sum(label_test == 1),
                sum(label_test == 0), length(positions), t_pred[["elapsed"]]))
