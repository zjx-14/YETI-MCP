#!/usr/bin/env Rscript
# CLI wrapper: the image has R package {dnase2tf} but no dnase2tf.R on PATH.
# Maps shell-style name=value to dnase2tf() (see package help).
#
# Doc vs implementation:
#   - datafilepath = directory + basename prefix; reads PREFIX_chr1.txt, PREFIX_chr2.txt, …
#   - hotspotfilename (doc) → formal arg is "filename" in this build (PEAK BED).
#   - mapfiledir = mappability directory (PeakSeq chr1b.out, chr2b.out, …).
#   - outputfilepath = directory + output prefix (BED/BG per FDR).

args <- commandArgs(trailingOnly = TRUE)
kv <- list()
for (a in args) {
	p <- strsplit(a, "=", fixed = TRUE)[[1]]
	if (length(p) >= 2) {
		key <- p[[1]]
		val <- paste(p[-1], collapse = "=")
		kv[[key]] <- val
	}
}
getv <- function(name, alt = NULL) {
	if (!is.null(kv[[name]])) return(kv[[name]])
	if (!is.null(alt) && !is.null(kv[[alt]])) return(kv[[alt]])
	stop("missing required argument: ", name, if (!is.null(alt)) paste0(" (or ", alt, ")") else "", call. = FALSE)
}

datafilepath <- getv("datafilepath")
filename <- getv("filename", alt = "hotspotfilename")
mapfiledir <- getv("mapfiledir")
outputfilepath <- getv("outputfilepath", alt = "outputfile")

# Optional args (omit empty strings so R uses defaults)
nz <- function(x) !is.null(x) && nzchar(x)

suppressPackageStartupMessages(library(dnase2tf))

# Patch container {dnase2tf} for sparse peaks / zero-footprint runs (naked DNA).
args_full <- commandArgs(trailingOnly = FALSE)
file_hits <- grep("^--file=", args_full)
cli_dir <- if (length(file_hits)) {
  dirname(normalizePath(sub("^--file=", "", args_full[file_hits[1L]])))
} else {
  "."
}
patch_path <- file.path(cli_dir, "dnase2tf_patch.R")
if (file.exists(patch_path)) {
  source(patch_path, local = TRUE)
  dnase2tf <- patch_dnase2tf(dnase2tf)
} else {
  warning("dnase2tf_patch.R not found beside CLI; using unpatched dnase2tf")
}

call_args <- list(
	datafilepath = datafilepath,
	filename = filename,
	mapfiledir = mapfiledir,
	outputfilepath = outputfilepath
)

if (nz(kv[["biascorrection"]])) {
	call_args$biascorrection <- kv[["biascorrection"]]
}
if (nz(kv[["assemseqdir"]])) {
	call_args$assemseqdir <- kv[["assemseqdir"]]
}
if (nz(kv[["dftfilename"]])) {
	call_args$dftfilename <- kv[["dftfilename"]]
}
if (nz(kv[["maxw"]])) {
	call_args$maxw <- as.integer(kv[["maxw"]])
}
if (nz(kv[["minw"]])) {
	call_args$minw <- as.integer(kv[["minw"]])
}
if (nz(kv[["z_threshold"]])) {
	call_args$z_threshold <- as.numeric(kv[["z_threshold"]])
}
if (nz(kv[["numworker"]])) {
	call_args$numworker <- as.integer(kv[["numworker"]])
}
if (nz(kv[["paired"]])) {
	v <- toupper(kv[["paired"]])
	call_args$paired <- v %in% c("TRUE", "T", "1", "YES")
}
# Multiple comma-separated FDRs: the vendored {dnase2tf} build uses
# `if (is.na(FDRs))` which errors when length(FDRs) > 1. Call once per FDR.
fdr_vec <- NULL
if (nz(kv[["FDRs"]])) {
	parts <- trimws(strsplit(kv[["FDRs"]], ",", fixed = TRUE)[[1]])
	fdr_vec <- as.numeric(parts)
}

if (is.null(fdr_vec)) {
	do.call(dnase2tf, call_args)
} else if (length(fdr_vec) == 1L) {
	call_args$FDRs <- fdr_vec
	do.call(dnase2tf, call_args)
} else {
	for (f in fdr_vec) {
		ca <- call_args
		ca$FDRs <- f
		do.call(dnase2tf, ca)
	}
}
