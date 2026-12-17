#!/usr/bin/env Rscript
# Build peak x cell_type SummarizedExperiment for g-chromVAR (biotools).
# Usage:
#   build_ct_counts_se.R <mode> <out_rds> --peaks <narrowPeak> --genome-fasta <hg38.fa> [mode-specific args]
#
# accessibility:
#   --fragments <tsv.gz> --barcode-map <tsv> --min-depth N --min-fragments-per-peak N
# footprint:
#   --footprint-dir <dir with one .bed per cell type, basename = CT name>

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 2) {
  stop(
    "Usage: build_ct_counts_se.R <accessibility|footprint> <out_rds> ",
    "--peaks <peaks> --genome-fasta <fasta> ..."
  )
}

mode <- tolower(trimws(args[[1]]))
out_rds <- args[[2]]
rest <- args[-(1:2)]
message("gchromvar build_ct_counts_se mode=", mode)

parse_kv <- function(x) {
  kv <- list()
  i <- 1L
  while (i <= length(x)) {
    key <- x[[i]]
    if (!startsWith(key, "--")) stop("expected --flag, got: ", key)
    key <- sub("^--", "", key)
    if (i == length(x)) stop("missing value for --", key)
    kv[[key]] <- x[[i + 1L]]
    i <- i + 2L
  }
  kv
}

opt <- parse_kv(rest)
peak_path <- opt$peaks
genome_fasta <- opt[["genome-fasta"]]
if (is.null(peak_path) || !file.exists(peak_path)) {
  stop("Missing or invalid --peaks: ", peak_path)
}
if (is.null(genome_fasta) || !file.exists(genome_fasta)) {
  stop("Missing or invalid --genome-fasta: ", genome_fasta)
}
fai_path <- paste0(genome_fasta, ".fai")
if (!file.exists(fai_path)) {
  stop("FASTA index missing (samtools faidx): ", fai_path)
}

`%||%` <- function(a, b) if (!is.null(a) && nzchar(a)) a else b
min_depth <- as.integer(opt[["min-depth"]] %||% "200")
min_fragments_per_peak <- as.integer(opt[["min-fragments-per-peak"]] %||% "5")

log_msg <- function(...) cat(format(Sys.time(), "%Y-%m-%d %H:%M:%S"), ..., "\n")

suppressPackageStartupMessages({
  library(chromVAR)
  library(gchromVAR)
  library(Rsamtools)
  library(GenomicRanges)
  library(SummarizedExperiment)
  library(Matrix)
  library(data.table)
})

ref <- FaFile(genome_fasta)
open(ref)
on.exit(close(ref), add = TRUE)
ref_chr <- paste0("chr", 1:22)
avail_chr <- intersect(ref_chr, as.character(seqnames(seqinfo(ref))))
if (length(avail_chr) == 0) {
  stop("No autosomes chr1-chr22 in FASTA: ", genome_fasta)
}
log_msg("genome_fasta:", genome_fasta, "autosomes:", length(avail_chr))

peaks <- readNarrowpeaks(peak_path, width = 500, non_overlapping = TRUE)
seqlevelsStyle(peaks) <- "UCSC"
genome(peaks) <- "hg38"
keep_peaks <- as.character(seqnames(peaks)) %in% avail_chr
if (any(!keep_peaks)) peaks <- peaks[keep_peaks]
seqlevels(peaks) <- intersect(seqlevels(peaks), avail_chr)
if (length(peaks) == 0) stop("No peaks on reference autosomes")
# width=500 is centered on the summit, so peaks near a chromosome end can
# start before 1 or run past the chromosome. addGCBias reads those bases
# from the FASTA and aborts. Drop them; every remaining peak stays 500 bp.
seqlengths(peaks) <- seqlengths(seqinfo(ref))[seqlevels(peaks)]
chrom_len <- seqlengths(peaks)[as.character(seqnames(peaks))]
outside <- start(peaks) < 1L | end(peaks) > chrom_len
outside[is.na(outside)] <- TRUE
if (any(outside)) {
  log_msg("drop peaks outside chromosomes after width=500:", sum(outside))
  peaks <- peaks[!outside]
}
if (length(peaks) == 0) stop("No peaks remain inside chromosome bounds")

build_accessibility <- function() {
  frag_path <- opt$fragments
  map_path <- opt[["barcode-map"]]
  if (is.null(frag_path) || !file.exists(frag_path)) {
    stop("accessibility mode requires --fragments")
  }
  if (is.null(map_path) || !file.exists(map_path)) {
    stop("accessibility mode requires --barcode-map")
  }

  bc_map <- fread(map_path, select = c("barcode", "cell_type"))
  if (nrow(bc_map) == 0) stop("empty barcode map: ", map_path)
  cell_types <- sort(unique(bc_map$cell_type))
  log_msg("cell types:", length(cell_types))

  frag <- fread(
    frag_path,
    col.names = c("chr", "start", "end", "cell"),
    showProgress = TRUE
  )
  frag <- frag[chr %in% avail_chr]
  frag[, cell_type := bc_map$cell_type[match(cell, bc_map$barcode)]]
  frag <- frag[!is.na(cell_type)]
  if (nrow(frag) == 0) stop("no fragments matched to cell types")

  ct_to_col <- setNames(seq_along(cell_types), cell_types)
  peak_chr <- as.character(seqnames(peaks))
  chroms <- intersect(unique(frag$chr), unique(peak_chr))
  pieces <- vector("list", length(chroms))

  for (ci in seq_along(chroms)) {
    ch <- chroms[ci]
    log_msg("  overlap", ch)
    peaks_chr <- peaks[peak_chr == ch]
    if (length(peaks_chr) == 0) next
    frag_chr <- frag[chr == ch]
    if (nrow(frag_chr) == 0) next
    frag.gr <- GRanges(
      frag_chr$chr,
      IRanges(start = frag_chr$start + 1L, end = frag_chr$end),
      cell_type = frag_chr$cell_type
    )
    hits <- findOverlaps(peaks_chr, frag.gr, ignore.strand = TRUE)
    if (length(hits) == 0) next
    peak_global <- which(peak_chr == ch)[queryHits(hits)]
    hit_dt <- data.table(
      peak_global = peak_global,
      cell_type = as.character(mcols(frag.gr)$cell_type[subjectHits(hits)])
    )
    count_dt <- hit_dt[, .N, by = .(peak_global, cell_type)]
    pieces[[ci]] <- data.table(
      i = count_dt$peak_global,
      j = ct_to_col[count_dt$cell_type],
      x = count_dt$N
    )
  }

  count_dt <- rbindlist(pieces)
  counts_mat <- sparseMatrix(
    i = count_dt$i,
    j = count_dt$j,
    x = count_dt$x,
    dims = c(length(peaks), length(cell_types)),
    dimnames = list(NULL, cell_types)
  )
  depths <- colSums(counts_mat)
  col_data <- DataFrame(depth = depths, row.names = cell_types)
  SummarizedExperiment(
    assays = list(counts = counts_mat),
    rowRanges = peaks,
    colData = col_data
  )
}

score_from_bed_dt <- function(dt) {
  if (ncol(dt) >= 5L) {
    v <- suppressWarnings(as.numeric(dt[[5L]]))
  } else if (ncol(dt) >= 4L) {
    v <- suppressWarnings(as.numeric(dt[[4L]]))
  } else {
    stop("footprint bed needs >= 4 columns")
  }
  abs(v)
}

build_footprint_manual <- function(peaks, bed_files) {
  ct_names <- tools::file_path_sans_ext(basename(bed_files))
  n_peaks <- length(peaks)
  n_ct <- length(bed_files)
  mat <- matrix(0, nrow = n_peaks, ncol = n_ct)
  colnames(mat) <- ct_names
  for (j in seq_along(bed_files)) {
    dt <- data.table::fread(
      bed_files[[j]],
      header = FALSE,
      sep = "\t",
      fill = TRUE,
      showProgress = FALSE
    )
    if (nrow(dt) == 0) next
    dt <- dt[nzchar(as.character(dt[[1L]]))]
    if (nrow(dt) == 0) next
    scores <- score_from_bed_dt(dt)
    fp <- GRanges(
      seqnames = dt[[1L]],
      ranges = IRanges(start = as.integer(dt[[2L]]) + 1L, end = as.integer(dt[[3L]])),
      score = scores
    )
    seqlevelsStyle(fp) <- seqlevelsStyle(peaks)
    hits <- findOverlaps(peaks, fp, ignore.strand = TRUE)
    if (length(hits) == 0) next
    qh <- queryHits(hits)
    sh <- subjectHits(hits)
    agg <- tapply(mcols(fp)$score[sh], qh, sum, default = 0)
    idx <- as.integer(names(agg))
    mat[idx, j] <- as.numeric(agg)
  }
  mat
}

build_footprint <- function() {
  fp_dir <- opt[["footprint-dir"]]
  if (is.null(fp_dir) || !dir.exists(fp_dir)) {
    stop("footprint mode requires --footprint-dir")
  }
  beds <- sort(list.files(fp_dir, pattern = "\\.bed$", full.names = TRUE))
  if (length(beds) == 0) stop("no .bed in footprint dir: ", fp_dir)
  log_msg("footprint BEDs:", length(beds))
  mat <- NULL
  w_se <- tryCatch(
    importBedScore(peaks, beds, colidx = 5, FUN = sum, default.val = 0),
    error = function(e) {
      log_msg("importBedScore failed:", conditionMessage(e))
      NULL
    }
  )
  if (!is.null(w_se)) {
    imp <- assay(w_se, "weights")
    if (ncol(imp) == length(beds)) {
      mat <- imp
      colnames(mat) <- tools::file_path_sans_ext(basename(beds))
      log_msg("importBedScore dim:", paste(dim(mat), collapse = " x "))
    } else {
      log_msg(
        "importBedScore ncol=", ncol(imp), " expected ", length(beds),
        "; using manual overlap"
      )
    }
  }
  if (is.null(mat)) {
    mat <- build_footprint_manual(peaks, beds)
    log_msg("manual footprint dim:", paste(dim(mat), collapse = " x "))
  }
  if (ncol(mat) < 2) {
    stop(
      "gchromvar footprint needs >= 2 cell types; got ncol=", ncol(mat),
      " from ", length(beds), " bed files in ", fp_dir
    )
  }
  if (any(mat < 0, na.rm = TRUE)) {
    log_msg("use abs() for negative footprint scores (n=", sum(mat < 0, na.rm = TRUE), ")")
    mat <- abs(mat)
  }
  depths <- colSums(mat)
  col_data <- DataFrame(depth = depths, row.names = colnames(mat))
  SummarizedExperiment(
    assays = list(counts = mat),
    rowRanges = peaks,
    colData = col_data
  )
}

counts_se <- if (mode == "accessibility") {
  build_accessibility()
} else if (mode == "footprint") {
  build_footprint()
} else {
  stop("mode must be accessibility or footprint, got: ", mode)
}

apply_filters <- function(se, depth, frags) {
  se <- filterSamples(se, min_depth = depth)
  filterPeaks(se, min_fragments_per_peak = frags)
}

apply_footprint_filters <- function(se_gc, depth) {
  depths <- colData(se_gc)$depth
  keep <- depths > 0
  if (sum(keep) < 2) {
    keep <- depths >= 0
  }
  if (sum(keep) < 2) {
    stop(
      "gchromvar footprint needs >= 2 cell types with signal; got ",
      sum(keep)
    )
  }
  if (depth > 0) {
    keep <- keep & (depths >= depth)
    if (sum(keep) < 2) {
      log_msg(
        "footprint min_depth=", depth, " left ", sum(keep),
        " cell types; keeping all depth>0"
      )
      keep <- depths > 0
    }
  }
  se_gc[, keep]
}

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

log_msg("before filter dim:", paste(dim(counts_se), collapse = " x "))
if (mode == "footprint") {
  counts_se <- apply_footprint_filters(counts_se, min_depth)
  counts_se <- chromVAR::addGCBias(counts_se, genome = ref)
} else {
  counts_se <- chromVAR::addGCBias(counts_se, genome = ref)
  counts_se <- apply_filters(counts_se, min_depth, min_fragments_per_peak)
}
log_msg("after filter dim:", paste(dim(counts_se), collapse = " x "))
mat <- assay(counts_se, "counts")
peak_keep <- rowSums(mat) > 0
if (!all(peak_keep)) {
  log_msg("drop zero-signal peaks:", sum(!peak_keep), "of", length(peak_keep))
  counts_se <- counts_se[peak_keep, ]
}
if (nrow(counts_se) == 0) {
  stop("gchromvar matrix has no peaks with signal after filtering")
}
counts_se <- sanitize_rowdata(counts_se)
mat <- assay(counts_se, "counts")
mat[is.na(mat) | is.infinite(mat)] <- 0
assay(counts_se, "counts") <- mat

dir.create(dirname(out_rds), recursive = TRUE, showWarnings = FALSE)
saveRDS(counts_se, out_rds)
log_msg("Wrote", out_rds)
cat("GCHROMVAR_MATRIX_OK\n")
