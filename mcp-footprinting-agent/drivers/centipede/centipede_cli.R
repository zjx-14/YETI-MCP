#!/usr/bin/env Rscript
# CENTIPEDE fit from FIMO sites + DNase BAM (see slowkow/CENTIPEDE.tutorial).
# Invoked from run_apptainer_centipede.sh inside the Apptainer image.
#
# Does NOT require {CENTIPEDE.tutorial}: FIMO→count-matrix logic is inlined from that package
# (same behavior as centipede_data / read_fimo in CENTIPEDE.tutorial).
#
# Modes (6th argument):
#   single — one FIMO pattern (default); one fit, one set of outputs
#   all    — split FIMO by pattern_name; one fit per motif (matrix width differs per motif)

msg_step <- function(...) cat(paste0("[Step] ", ..., "\n"))
msg_info <- function(...) cat(paste0("[Info] ", ..., "\n"))
msg_done <- function(...) cat(paste0("[Done] ", ..., "\n"))
msg_error <- function(...) cat(paste0("[Error] ", ..., "\n"), file = stderr())
msg_blank <- function() cat("\n")

# ---- Inlined from CENTIPEDE.tutorial (R/functions.R); avoids library(CENTIPEDE.tutorial) ----

parse_region <- function(region) {
	xs <- strsplit(region, ":", fixed = TRUE)[[1L]]
	chrom <- xs[[1L]]
	xs <- as.numeric(strsplit(xs[[2L]], "-", fixed = TRUE)[[1L]])
	list(chrom = chrom, start = xs[[1L]], end = xs[[2L]])
}

normalize_fimo_colnames <- function(nms) {
	nms <- sub("^#\\s*", "", nms)
	nms <- tolower(trimws(nms))
	nms <- gsub("\\s+", "_", nms)
	nms <- gsub("-", "_", nms)
	nms
}

# Base R only (images may lack {readr}); supports plain or gzip paths ending in .gz
read_tsv_df <- function(path) {
	is_gz <- grepl("\\.gz$", path, ignore.case = TRUE)
	con <- if (is_gz) gzfile(path, "rt") else file(path, "rt")
	on.exit(close(con), add = TRUE)
	read.delim(
		con,
		stringsAsFactors = FALSE,
		quote = "",
		comment.char = "",
		check.names = FALSE,
		fill = TRUE,
		na.strings = c("NA", "")
	)
}

write_tsv_df <- function(x, path) {
	is_gz <- grepl("\\.gz$", path, ignore.case = TRUE)
	con <- if (is_gz) gzfile(path, "wt") else file(path, "wt")
	on.exit(close(con), add = TRUE)
	write.table(
		x,
		file = con,
		sep = "\t",
		quote = FALSE,
		row.names = FALSE,
		na = ""
	)
}

read_fimo_local <- function(fimo_file, pvalue = 1e-4, ...) {
	dat <- read_tsv_df(fimo_file)
	names(dat) <- normalize_fimo_colnames(names(dat))
	if ("motif_id" %in% names(dat) && !"pattern_name" %in% names(dat)) {
		names(dat)[names(dat) == "motif_id"] <- "pattern_name"
	}
	req <- c("sequence_name", "start", "stop", "score", "p_value")
	miss <- setdiff(req, names(dat))
	if (length(miss)) {
		stop(
			"FIMO table missing columns after normalize: ",
			paste(miss, collapse = ", "),
			"; have: ",
			paste(names(dat), collapse = ", ")
		)
	}
	dat$start <- as.integer(dat$start)
	dat$stop <- as.integer(dat$stop)
	dat$score <- as.numeric(dat$score)
	dat$p_value <- as.numeric(dat$p_value)
	sites <- dat[!is.na(dat$p_value) & dat$p_value < pvalue, , drop = FALSE]
	if (nrow(sites) < 1L) {
		stop(sprintf("No significant sites for '%s'", fimo_file))
	}
	sites$region <- paste(sites$sequence_name, sites$start, sites$stop)
	sites <- sites[with(sites, order(sequence_name, start, stop, -score)), , drop = FALSE]
	dup <- duplicated(sites$region)
	if (any(dup)) {
		sites <- sites[!dup, , drop = FALSE]
	}
	sites$region <- NULL
	sites
}

# Cut-site offsets for an assay, mirroring drivers/_lib/assay.sh (read it for why).
# Returns c(plus, minus) applied to the strand-specific 5'-most aligned base:
# DNase I nicks at that base, Tn5 inserts 4 bp inside it on either strand.
assay_norm_r <- function(assay) {
	if (is.null(assay) || length(assay) != 1L || is.na(assay)) return("DNASE")
	a <- toupper(gsub("[ _-]", "", as.character(assay)))
	if (nchar(a) == 0L || substr(a, 1L, 1L) == "{") return("DNASE")
	# Already shifted upstream (see assay_resolve in _lib/assay.sh).
	if (grepl("PRESHIFT45", a)) return("PRESHIFT45")
	if (grepl("PRESHIFT44|PRESHIFTED", a)) return("PRESHIFT44")
	# A pseudo-cutsite record's coordinate is already the signal: never shifted.
	# Tested first because some spellings match both patterns.
	if (grepl("PSEUDOCUTSITE|PSEUDOCUT", a)) return("PSEUDOCUTSITE")
	# "ACCESS-ATAC" contains "ATAC", so deaminase has to be tested before ATAC.
	if (grepl("DEAMINASE|ACCESS|DDDA", a)) return("DEAMINASE")
	if (grepl("SCATAC|SINGLECELLATAC", a)) return("SCATAC")
	if (grepl("ATAC", a)) return("ATAC")
	"DNASE"
}

# Pipeline centipede_env.centipede_run_env / read_cut_position (fa2921f).
# NULL means DNase: minus-strand cut is pos + qwidth.
# A finite pair, including 0/0, uses the ATAC branch even when both shifts are 0
# (scATAC / Cell Ranger +4/-5). Raw ATAC and deaminase are +4/-5.
centipede_atac_shift <- function(assay) {
	n <- assay_norm_r(assay)
	if (n %in% c("ATAC", "DEAMINASE")) return(list(plus = 4L, minus = -5L))
	if (n == "PRESHIFT45") return(list(plus = 0L, minus = 0L))
	# Pipeline has no +4/-4 input. This is the half-open residual that walks a
	# scPrinter +4/-4 alignment back onto +4/-5 (assay_bam_offset PRESHIFT44).
	if (n == "PRESHIFT44") return(list(plus = 0L, minus = -2L))
	NULL
}

read_cut_position <- function(pos, qwidth, strand, atac_shift = NULL) {
	s <- as.character(strand)
	if (!is.null(atac_shift)) {
		if (s == "+") {
			return(as.numeric(pos) + atac_shift$plus)
		}
		if (s == "-") {
			# 0-based exclusive fragment end + minus_shift (pipelines/centipede/centipede_cli.R).
			ref_end_0 <- as.numeric(pos) - 1 + as.integer(qwidth)
			return(ref_end_0 + atac_shift$minus)
		}
	}
	neg_shift <- as.integer(qwidth) * as.numeric(s == "-")
	as.numeric(pos) + neg_shift
}

centipede_data_local <- function(bam_file, fimo_file, pvalue = 1e-4, flank_size = 100L,
                                 atac_shift = NULL, ...) {
	if (!is.null(atac_shift)) {
		msg_info(paste0(
			"ATAC/scATAC Tn5 cut shift: plus=",
			atac_shift$plus,
			", minus=",
			atac_shift$minus
		))
	}
	sites <- read_fimo_local(fimo_file = fimo_file, pvalue = pvalue, ...)
	sites$start <- sites$start - as.integer(flank_size)
	sites$stop <- sites$stop + as.integer(flank_size)
	bai <- paste0(bam_file, ".bai")
	if (!file.exists(bai)) {
		message("Indexing the BAM file... this may take several minutes.")
		Rsamtools::indexBam(bam_file, overwrite = FALSE)
	}
	bam_list <- Rsamtools::scanBam(
		file = bam_file,
		param = Rsamtools::ScanBamParam(
			which = GenomicRanges::GRanges(
				seqnames = sites$sequence_name,
				ranges = IRanges::IRanges(
					start = sites$start,
					end = sites$stop
				)
			),
			what = c("strand", "pos", "qwidth")
		)
	)
	if (length(bam_list) == 0L) {
		stop(sprintf("No reads fall in sites from '%s'\n", fimo_file))
	}
	regions <- lapply(names(bam_list), parse_region)
	regions <- data.frame(
		sequence_name = unlist(lapply(regions, function(x) x[["chrom"]])),
		start = as.numeric(unlist(lapply(regions, function(x) x[["start"]]))),
		stop = as.numeric(unlist(lapply(regions, function(x) x[["end"]]))),
		stringsAsFactors = FALSE
	)
	regions$index <- seq_len(nrow(regions))
	regions <- merge(regions, sites)
	regions <- regions[with(regions, order(sequence_name, start, stop)), , drop = FALSE]
	bam_list <- bam_list[regions$index]
	regions$index <- NULL
	if (nrow(regions) != length(bam_list)) {
		stop(sprintf(
			"ERROR: %d regions and %d in bam_list. '%s'\n",
			nrow(regions),
			length(bam_list),
			fimo_file
		))
	}
	mat <- do.call(rbind, lapply(seq_along(bam_list), function(i) {
		region <- parse_region(names(bam_list)[[i]])
		region_len <- abs(region$end - region$start) + 1L
		item <- bam_list[[i]]
		position <- mapply(
			read_cut_position,
			item$pos,
			item$qwidth,
			item$strand,
			MoreArgs = list(atac_shift = atac_shift),
			USE.NAMES = FALSE
		)
		idx <- position >= region$start & position <= region$end
		if (sum(idx) == 0L) {
			return(rep(0, 2L * region_len))
		}
		strand <- item$strand[idx]
		position <- position[idx]
		is.neg <- as.numeric(strand == "-")
		j <- 1L + position - region$start + (region_len * is.neg)
		as.numeric(table(factor(j, levels = seq_len(2L * region_len))))
	}))
	rownames(mat) <- names(bam_list)
	list(mat = mat, regions = regions)
}

read_fimo_table_all_patterns <- function(path) {
	dat <- read_tsv_df(path)
	names(dat) <- normalize_fimo_colnames(names(dat))
	if ("motif_id" %in% names(dat) && !"pattern_name" %in% names(dat)) {
		names(dat)[names(dat) == "motif_id"] <- "pattern_name"
	}
	if (!"pattern_name" %in% names(dat)) {
		stop(
			"FIMO table has no pattern_name (or motif_id); colnames: ",
			paste(names(dat), collapse = ", ")
		)
	}
	if (!"p_value" %in% names(dat)) {
		stop(
			"FIMO table has no p_value; colnames: ",
			paste(names(dat), collapse = ", ")
		)
	}
	dat$start <- as.integer(dat$start)
	dat$stop <- as.integer(dat$stop)
	dat$score <- as.numeric(dat$score)
	dat$p_value <- as.numeric(dat$p_value)
	dat
}

# -------------------------------------------------------------------------------------------

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 3L) {
	msg_error("Usage: centipede_cli.R <bam> <fimo.txt.gz> <out_prefix> [pvalue] [flank] [single|all] [assay]")
	quit(status = 2)
}

bam <- args[[1]]
fimo <- args[[2]]
out_prefix <- args[[3]]
pvalue <- if (length(args) >= 4L) as.numeric(args[[4]]) else 1e-4
flank <- if (length(args) >= 5L) as.integer(args[[5]]) else 100L
mode <- if (length(args) >= 6L) tolower(args[[6]]) else "single"
assay <- if (length(args) >= 7L) args[[7]] else "DNase"
atac_shift <- centipede_atac_shift(assay)
if (!mode %in% c("single", "all")) {
	msg_error("6th argument must be 'single' or 'all', got: ", mode)
	quit(status = 2)
}

save_pdf <- Sys.getenv("CENTIPEDE_ALL_MOTIFS_PDF", "0") %in% c("1", "true", "TRUE", "yes", "YES")

if (!is.finite(pvalue) || pvalue <= 0) {
	msg_error("pvalue must be a positive finite number")
	quit(status = 1)
}
if (!is.integer(flank) || length(flank) != 1L || flank < 1L) {
	msg_error("flank must be a positive integer")
	quit(status = 1)
}
if (!file.exists(bam)) {
	msg_error("BAM not found: ", bam)
	quit(status = 1)
}
if (!file.exists(fimo)) {
	msg_error("FIMO file not found: ", fimo)
	quit(status = 1)
}

suppressPackageStartupMessages({
	library(Rsamtools)
	library(GenomicRanges)
	library(CENTIPEDE)
})

safe_motif_filename <- function(m) {
	x <- gsub("[^A-Za-z0-9._-]+", "_", m, perl = TRUE)
	if (!nzchar(x)) {
		x <- "motif"
	}
	x
}

# fitCentipede -> clipExtremes -> quantile() disallows NA/NaN; drop all-zero sites and coerce counts.
prepare_cen_for_fit <- function(cen) {
	mat <- as.matrix(cen$mat)
	storage.mode(mat) <- "double"
	mat[!is.finite(mat)] <- 0
	pc <- suppressWarnings(as.numeric(Sys.getenv("CENTIPEDE_PSEUDOCOUNT", "1")))
	if (is.finite(pc) && pc > 0) {
		mat <- mat + pc
	}
	rs <- rowSums(mat)
	keep <- rs > 0
	if (!any(keep)) {
		stop("All sites have zero read counts in flanking windows — check BAM / contig names vs FIMO.")
	}
	nd <- sum(!keep)
	if (nd > 0L) {
		msg_info(paste0("prepare_cen_for_fit: dropped ", nd, " sites with rowSums(mat)==0"))
	}
	cen$mat <- mat[keep, , drop = FALSE]
	cen$regions <- cen$regions[keep, , drop = FALSE]
	cen
}

# Infer footprint core from fitCentipede LambdaParList. Copied from
# pipelines/centipede/centipede_cli.R at fa2921f (defaults core_min_bp=6,
# core_max_bp=50, core_drop_frac=0.35). sites.tsv start/stop are that core,
# and core_width tells the BED assembler to pass the coordinates through.
read_core_params <- function() {
	min_bp <- suppressWarnings(as.integer(Sys.getenv("CENTIPEDE_CORE_MIN_BP", "6")))
	max_bp <- suppressWarnings(as.integer(Sys.getenv("CENTIPEDE_CORE_MAX_BP", "50")))
	drop_frac <- suppressWarnings(as.numeric(Sys.getenv("CENTIPEDE_CORE_DROP_FRAC", "0.35")))
	if (!is.finite(min_bp) || min_bp < 1L) {
		min_bp <- 6L
	}
	if (!is.finite(max_bp) || max_bp < min_bp) {
		max_bp <- 50L
	}
	if (!is.finite(drop_frac) || drop_frac <= 0 || drop_frac >= 1) {
		drop_frac <- 0.35
	}
	list(min_bp = min_bp, max_bp = max_bp, drop_frac = drop_frac)
}

infer_core_profile_bounds <- function(
	lambda_vec,
	flank,
	motif_len,
	min_bp = 6L,
	max_bp = 50L,
	drop_frac = 0.35
) {
	region_len <- as.integer(length(lambda_vec) %/% 2L)
	if (region_len < 3L || length(lambda_vec) < 2L * region_len) {
		half <- max(1L, as.integer(motif_len %/% 2L))
		center <- max(1L, min(region_len, as.integer(flank) + half))
		return(c(left = max(1L, center - half), right = min(region_len, center + half)))
	}
	fwd <- as.numeric(lambda_vec[seq_len(region_len)])
	rev <- as.numeric(lambda_vec[region_len + seq_len(region_len)])
	rev <- rev[length(rev):1L]
	prof <- (fwd + rev) / 2
	prof[!is.finite(prof)] <- 0
	s <- sum(prof)
	if (is.finite(s) && s > 0) {
		prof <- prof / s
	}

	flank_n <- min(as.integer(flank), max(1L, region_len %/% 4L))
	flank_idx <- unique(c(seq_len(flank_n), seq(max(1L, region_len - flank_n + 1L), region_len)))
	open_rate <- mean(prof[flank_idx])
	if (!is.finite(open_rate) || open_rate <= 0) {
		open_rate <- stats::median(prof)
	}
	if (!is.finite(open_rate) || open_rate <= 0) {
		open_rate <- 1 / region_len
	}

	center <- as.integer(flank) + max(1L, as.integer(motif_len %/% 2L))
	center <- max(1L, min(region_len, center))
	thresh <- open_rate * (1 - drop_frac)
	is_fp <- prof <= thresh

	left <- center
	while (left > 1L && is_fp[left - 1L]) {
		left <- left - 1L
	}
	right <- center
	while (right < region_len && is_fp[right + 1L]) {
		right <- right + 1L
	}
	if (left > right || !any(is_fp)) {
		half <- max(1L, as.integer(motif_len %/% 2L))
		left <- max(1L, center - half)
		right <- min(region_len, center + half)
	}

	width <- right - left + 1L
	if (width < min_bp) {
		need <- min_bp - width
		left <- max(1L, left - need %/% 2L)
		right <- min(region_len, right + (need - need %/% 2L))
		width <- right - left + 1L
	}
	if (width > max_bp) {
		trim <- width - max_bp
		left <- left + trim %/% 2L
		right <- right - (trim - trim %/% 2L)
	}
	c(left = left, right = right)
}

apply_core_bed_coords <- function(regions, fit, flank, n_col, core_params = read_core_params()) {
	region_len <- as.integer(n_col %/% 2L)
	motif_len <- as.integer(region_len - 2L * as.integer(flank))
	if (!is.finite(motif_len) || motif_len < 1L) {
		motif_len <- 1L
	}
	bounds <- infer_core_profile_bounds(
		fit$LambdaParList[[1]],
		flank = flank,
		motif_len = motif_len,
		min_bp = core_params$min_bp,
		max_bp = core_params$max_bp,
		drop_frac = core_params$drop_frac
	)
	reg_start <- as.numeric(regions$start)
	core_start <- reg_start + bounds[["left"]] - 1
	core_stop <- reg_start + bounds[["right"]]
	list(
		start = core_start,
		stop = core_stop,
		core_width = bounds[["right"]] - bounds[["left"]] + 1L,
		profile_left = bounds[["left"]],
		profile_right = bounds[["right"]]
	)
}

write_sites_table <- function(cen, fit, sites_path, flank, core_params = read_core_params()) {
	o <- data.frame(cen$regions, PostPr = fit$PostPr, stringsAsFactors = FALSE)
	core <- apply_core_bed_coords(o, fit, flank, ncol(cen$mat), core_params)
	o$start <- core$start
	o$stop <- core$stop
	o$core_width <- core$core_width
	write.table(
		o,
		file = sites_path,
		sep = "\t",
		quote = FALSE,
		row.names = FALSE
	)
	msg_info(
		paste0(
			"Sites TSV (inferred core BED): ",
			sites_path,
			" width=",
			core$core_width[[1L]],
			"bp"
		)
	)
}

write_outputs <- function(cen, fit, tag) {
	rds_path <- paste0(out_prefix, "__", tag, "_centipede.rds")
	saveRDS(
		list(cen = cen, fit = fit, pvalue = pvalue, flank = flank, motif = tag),
		file = rds_path
	)
	msg_info(paste0("RDS: ", rds_path))
	sites_path <- paste0(out_prefix, "__", tag, "_sites.tsv")
	write_sites_table(cen, fit, sites_path, flank)
}

split_out_prefix <- function(prefix) {
	dir_part <- dirname(prefix)
	base_part <- basename(prefix)
	if (!nzchar(dir_part) || identical(dir_part, ".")) {
		dir_part <- getwd()
	}
	list(dir = dir_part, base = base_part)
}

if (mode == "single") {
	msg_step("1 — centipede_data_local (read starts around FIMO sites)")
	msg_info(paste0("BAM: ", bam))
	msg_info(paste0("FIMO: ", fimo))
	msg_info(paste0("pvalue (FIMO site filter): ", pvalue, "; flank (bp): ", flank))
	cen <- tryCatch(
		centipede_data_local(
			bam_file = bam,
			fimo_file = fimo,
			pvalue = pvalue,
			flank_size = flank,
			atac_shift = atac_shift
		),
		error = identity
	)
	if (inherits(cen, "error")) {
		msg_error(conditionMessage(cen))
		quit(status = 1)
	}
	if (nrow(cen$mat) < 1L) {
		msg_error("No sites left after centipede_data_local — check FIMO/BAM/motif.")
		quit(status = 1)
	}
	msg_info(paste0("Rows in count matrix: ", nrow(cen$mat)))
	cen <- tryCatch(
		prepare_cen_for_fit(cen),
		error = identity
	)
	if (inherits(cen, "error")) {
		msg_error(conditionMessage(cen))
		quit(status = 1)
	}
	msg_info(paste0("Rows for fitCentipede: ", nrow(cen$mat)))

	msg_step("2 — fitCentipede")
	fit <- fitCentipede(
		Xlist = list(DNase = cen$mat),
		Y = as.matrix(data.frame(Intercept = rep(1, nrow(cen$mat))))
	)

	msg_step("3 — Write RDS, site table, footprint profile PDF")
	rds_path <- paste0(out_prefix, "_centipede.rds")
	saveRDS(
		list(cen = cen, fit = fit, pvalue = pvalue, flank = flank),
		file = rds_path
	)
	msg_info(paste0("RDS: ", rds_path))
	sites_path <- paste0(out_prefix, "_sites.tsv")
	write_sites_table(cen, fit, sites_path, flank)

	halfw <- as.integer(ncol(cen$mat) %/% 2L)
	mlen <- as.integer(halfw - 2L * flank)
	if (!is.finite(mlen) || mlen < 1L) {
		mlen <- 1L
	}
	pdf_path <- paste0(out_prefix, "_profile.pdf")
	grDevices::pdf(pdf_path, width = 6, height = 4)
	CENTIPEDE::plotProfile(fit$LambdaParList[[1]], Mlen = mlen)
	grDevices::dev.off()
	msg_info(paste0("PDF: ", pdf_path))

	msg_blank()
	msg_done("centipede_cli.R finished (single)")
	quit(status = 0)
}

msg_step("1 — Read FIMO (all patterns); split by pattern_name for separate CENTIPEDE fits")
msg_info(paste0("BAM: ", bam))
msg_info(paste0("FIMO: ", fimo))
msg_info(paste0("pvalue (FIMO site filter): ", pvalue, "; flank (bp): ", flank))
if (!save_pdf) {
	msg_info("Per-motif PDFs disabled (set CENTIPEDE_ALL_MOTIFS_PDF=1 to enable)")
}

sites <- tryCatch(
	read_fimo_table_all_patterns(fimo),
	error = identity
)
if (inherits(sites, "error")) {
	msg_error(conditionMessage(sites))
	quit(status = 1)
}

sites <- sites[!is.na(sites$p_value) & sites$p_value < pvalue, , drop = FALSE]
if (nrow(sites) < 1L) {
	msg_error("No FIMO rows pass p-value filter")
	quit(status = 1)
}

motifs <- sort(unique(as.character(sites$pattern_name)))
if (length(motifs) < 1L) {
	msg_error("No pattern_name left after p-value filter")
	quit(status = 1)
}
msg_info(paste0("Distinct pattern_name values: ", length(motifs)))

summary_path <- paste0(out_prefix, "_allmotifs_summary.tsv")
sum_rows <- list()
ok_n <- 0L
skip_n <- 0L
op <- split_out_prefix(out_prefix)
single_dir <- file.path(op$dir, "single_motif_result")
if (!dir.exists(single_dir)) {
	dir.create(single_dir, recursive = TRUE, showWarnings = FALSE)
}
single_prefix <- file.path(single_dir, op$base)
msg_info(paste0("Per-motif output dir: ", single_dir))

for (i in seq_along(motifs)) {
	m <- motifs[[i]]
	tag <- safe_motif_filename(m)
	sub <- sites[sites$pattern_name == m, , drop = FALSE]
	if (nrow(sub) < 1L) {
		next
	}
	if (i %% 50L == 1L || i == length(motifs)) {
		msg_info(paste0("[", i, "/", length(motifs), "] motif ", m, " — FIMO rows: ", nrow(sub)))
	}

	tf <- tempfile(pattern = "fimo_sub_", fileext = ".tsv.gz")
	write_tsv_df(sub, tf)

	cen <- tryCatch(
		centipede_data_local(
			bam_file = bam,
			fimo_file = tf,
			pvalue = pvalue,
			flank_size = flank,
			atac_shift = atac_shift
		),
		error = identity
	)
	unlink(tf)
	if (inherits(cen, "error")) {
		skip_n <- skip_n + 1L
		sum_rows[[length(sum_rows) + 1L]] <- data.frame(
			pattern_name = m,
			status = "skip_centipede_data",
			n_fit_rows = NA_integer_,
			message = conditionMessage(cen),
			stringsAsFactors = FALSE
		)
		next
	}
	if (nrow(cen$mat) < 1L) {
		skip_n <- skip_n + 1L
		sum_rows[[length(sum_rows) + 1L]] <- data.frame(
			pattern_name = m,
			status = "no_rows",
			n_fit_rows = 0L,
			message = "",
			stringsAsFactors = FALSE
		)
		next
	}

	cen <- tryCatch(
		prepare_cen_for_fit(cen),
		error = identity
	)
	if (inherits(cen, "error")) {
		skip_n <- skip_n + 1L
		sum_rows[[length(sum_rows) + 1L]] <- data.frame(
			pattern_name = m,
			status = "skip_prepare_cen",
			n_fit_rows = NA_integer_,
			message = conditionMessage(cen),
			stringsAsFactors = FALSE
		)
		next
	}

	fit <- tryCatch(
		fitCentipede(
			Xlist = list(DNase = cen$mat),
			Y = as.matrix(data.frame(Intercept = rep(1, nrow(cen$mat))))
		),
		error = identity
	)
	if (inherits(fit, "error")) {
		skip_n <- skip_n + 1L
		sum_rows[[length(sum_rows) + 1L]] <- data.frame(
			pattern_name = m,
			status = "skip_fitCentipede",
			n_fit_rows = nrow(cen$mat),
			message = conditionMessage(fit),
			stringsAsFactors = FALSE
		)
		next
	}

	old_out_prefix <- out_prefix
	out_prefix <- single_prefix
	write_outputs(cen, fit, tag)
	out_prefix <- old_out_prefix
	if (save_pdf) {
		halfw <- as.integer(ncol(cen$mat) %/% 2L)
		mlen <- as.integer(halfw - 2L * flank)
		if (!is.finite(mlen) || mlen < 1L) {
			mlen <- 1L
		}
		pdf_path <- paste0(single_prefix, "__", tag, "_profile.pdf")
		grDevices::pdf(pdf_path, width = 6, height = 4)
		CENTIPEDE::plotProfile(fit$LambdaParList[[1]], Mlen = mlen)
		grDevices::dev.off()
		msg_info(paste0("PDF: ", pdf_path))
	}

	ok_n <- ok_n + 1L
	sum_rows[[length(sum_rows) + 1L]] <- data.frame(
		pattern_name = m,
		status = "ok",
		n_fit_rows = nrow(cen$mat),
		message = "",
		stringsAsFactors = FALSE
	)
}

if (length(sum_rows) < 1L) {
	msg_error("No motifs produced summary rows")
	quit(status = 1)
}
sdf <- do.call(rbind, sum_rows)
write.table(sdf, file = summary_path, sep = "\t", quote = FALSE, row.names = FALSE)
msg_info(paste0("Summary TSV: ", summary_path))
msg_info(paste0("Motifs fitted OK: ", ok_n, "; skipped / failed: ", skip_n))

msg_blank()
msg_done("centipede_cli.R finished (all motifs)")
