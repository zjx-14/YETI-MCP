# PIQ runtime configuration for hg38 (no network / no biocLite).
# Use this file instead of /app/piq-single/common.r + common.global.r.
#
# Package load order matches /app/piq-single/load_libraries.R (dyn.load RSofia.so
# before Rcpp, then Rcpp Module + RSofiaFacade in globalenv). Requires PIQ SIF.
#
# After load_libraries.R, attach RSofia so cluster.r can call sofia() (not only
# RSofiaFacade in globalenv).

set.seed(1)

# Align with PIQ_THREADS in run_apptainer_PIQ.sh (OMP / parallel helpers).
# R 3.6.x does not allow identifiers starting with "_" (use piq_threads_int).
piq_threads_int <- suppressWarnings(as.integer(Sys.getenv("PIQ_THREADS", "16")))
if (!is.na(piq_threads_int) && piq_threads_int >= 1L) {
  options(mc.cores = piq_threads_int)
}

if (!file.exists("/app/piq-single/load_libraries.R")) {
  stop("common.hg38.r must run inside the PIQ container: /app/piq-single/load_libraries.R not found")
}
source("/app/piq-single/load_libraries.R")
suppressPackageStartupMessages(library(RSofia))
suppressPackageStartupMessages(library(Matrix))

# BSgenome.Hsapiens.UCSC.hg38 is already attached by load_libraries.R
genome <- BSgenome::getBSgenome("BSgenome.Hsapiens.UCSC.hg38")

#####
# Window / speed (from common.global.r)

wsize <- 300
fast.mode <- TRUE
# Overwritten at run time from [tools.piq].avoid_seqbias (see pipelines/piq/common_r.py)
avoid.seqbias <- FALSE

#####
# Check before running

mapq <- -1

#####
# Run mode

overwrite <- TRUE
purity.cut <- 0.7

#####
# Motif options (used by pwmmatch; FIMO + bed2pwm still honor maxcand-like limits via input sites)

motifcut <- 5
maxcand <- 100000
nkmer <- 5000000

whitelist <- NULL
blacklist <- NULL
flank.blacklist <- TRUE
remove.repeatmask <- FALSE

plot.wind <- wsize
plot.bothstrand <- TRUE
