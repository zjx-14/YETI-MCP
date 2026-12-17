# Runtime patches for the container {dnase2tf} package (no source install).
#
# Bug 1: callFootprintsPerChrom uses `next` when a chromosome has zero hotspot rows.
# Bug 2: merge uses $ on failed mclapply workers (atomic vectors).
# Bug 3: quantile(fprandom[, 4], fdr) fails when no random footprints were sampled.

.empty_fp_mat <- function() matrix(numeric(0), ncol = 5)

.nrow_safe <- function(x) {
    if (is.null(x) || !is.matrix(x)) return(0L)
    nr <- NROW(x)
    if (length(nr) != 1L || is.na(nr)) return(0L)
    as.integer(nr)
}

.has_fp_rows <- function(x) .nrow_safe(x) > 0L

.patch_deparse_lines <- function(lines) {
    out <- character(0)
    i <- 1L
    while (i <= length(lines)) {
        line <- lines[i]
        if (grepl("length\\(hotspotarray\\$st\\) == 0", line, perl = TRUE) &&
            i < length(lines) && grepl("^\\s*next\\s*$", lines[i + 1L], perl = TRUE)) {
            out <- c(
                out,
                "        if (length(hotspotarray$st) == 0) {",
                "            return(list(fplistResult = .empty_fp_mat(), fprandomResult = .empty_fp_mat()))",
                "        }"
            )
            i <- i + 2L
            next
        }
        if (grepl("fplist = rbind\\(fplist, Result\\[\\[ch\\]\\]\\$fplistResult\\)", line, perl = TRUE)) {
            indent <- sub("^(\\s*).*$", "\\1", line)
            out <- c(
                out,
                paste0(indent, "item <- Result[[ch]]"),
                paste0(indent, "if (is.list(item) && .has_fp_rows(item$fplistResult))"),
                paste0(indent, "    fplist = rbind(fplist, item$fplistResult)")
            )
            i <- i + 1L
            next
        }
        if (grepl("fprandom = rbind\\(fprandom, Result\\[\\[ch\\]\\]\\$fprandomResult\\)", line, perl = TRUE)) {
            indent <- sub("^(\\s*).*$", "\\1", line)
            out <- c(
                out,
                paste0(indent, "if (is.list(item) && .has_fp_rows(item$fprandomResult))"),
                paste0(indent, "    fprandom = rbind(fprandom, item$fprandomResult)")
            )
            i <- i + 1L
            next
        }
        if (grepl("selection = fplist\\[, 4\\] <= quantile\\(fprandom\\[, 4\\], fdr\\)", line, perl = TRUE)) {
            indent <- sub("^(\\s*).*$", "\\1", line)
            out <- c(
                out,
                paste0(
                    indent,
                    "selection = if (.nrow_safe(fplist) == 0L || .nrow_safe(fprandom) == 0L) "
                ),
                paste0(indent, "    rep(FALSE, .nrow_safe(fplist)) "),
                paste0(indent, "else fplist[, 4] <= quantile(fprandom[, 4], fdr)")
            )
            i <- i + 1L
            next
        }
        out <- c(out, line)
        i <- i + 1L
    }
    out
}

patch_dnase2tf <- function(fn) {
    lines <- deparse(body(fn), width.cutoff = 500L)
    patched <- .patch_deparse_lines(lines)
    if (identical(patched, lines)) {
        warning("dnase2tf_patch: expected patterns not found; using original dnase2tf")
        return(fn)
    }
    patched_expr <- parse(text = patched)
    new_fn <- fn
    body(new_fn) <- patched_expr[[1L]]
    new_fn
}
