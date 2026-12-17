#!/usr/bin/env python3
"""Post-process a caller's output into something comparable and returnable.

Three jobs, in order of how badly they bite:

1. UNDO ANY CHROMOSOME RENAME. If the inputs disagreed on naming, normalize_inputs
   rewrote the peaks to match the BAM. Results then come back in the BAM's
   convention, which is not the one the user supplied — their downstream
   intersect against their own annotation would silently miss everything. The
   rename is recorded at normalisation time precisely so it can be inverted here.

2. VALIDATE. Empty, unsorted, or malformed BED is worth saying out loud. A caller
   that exits 0 having written nothing is a common and easily missed outcome.

3. STATE WHAT THE SCORE MEANS. Every caller in this registry writes column 5, and
   no two agree on what it is: Wellington writes a negative log-likelihood where
   more negative is stronger, HINT a positive tag count, DNase2TF an FDR where
   SMALLER is better. Ranking or thresholding across callers without knowing this
   produces confident nonsense, so the semantics travel with the results.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Same directory as this file, so the plain import resolves when the driver runs as
# `python3 /opt/mcp_drivers/_lib/finalize_outputs.py` (sys.path[0] is the script dir).
import score_hooks
from footprint_qc import assess_footprints

# Column-5 semantics per caller, read off each driver's own conversion step rather
# than recalled. Two entries were wrong on the first pass and are worth naming,
# because a wrong direction inverts every ranking built on it:
#   - footprint-tools canonical BED is denovo FDR 0.01 scored with -log10(FDR).
#   - Neph is higher_is_stronger: neph_merge_bed.py writes -FOS.
# Anything not verified against its driver stays "unknown" instead of being guessed.
SCORE_SEMANTICS: dict[str, dict[str, str]] = {
    # The direction is taken from the one module that defines it, not restated:
    # this table PRODUCES footprints.summary.json and score_hooks CONSUMES it, so a
    # literal here would be a second copy of the same fact and free to drift out of
    # agreement with the code that actually ranks on it.
    "wellington":      {"meaning": "Wellington log-likelihood (negative)",
                        "direction": score_hooks.LOWER_IS_STRONGER, "verified": "driver output"},
    "dnase2tf":        {"meaning": "abs(DNase2TF p/score) in BED5 col5",
                        "direction": "higher_is_stronger", "verified": "footprint_bed.py abs()"},
    "neph":            {"meaning": "-FOS (negated footprint occupancy score)",
                        "direction": "higher_is_stronger", "verified": "neph_merge_bed.py"},
    "footprint-tools": {"meaning": "-log10(FDR) from detect.bedgraph on denovo FDR 0.01 intervals",
                        "direction": "higher_is_stronger", "verified": "ft_canonical_bed.py"},
    "tobias":          {"meaning": "BINDetect footprint score",
                        "direction": "higher_is_stronger", "verified": "run_tobias.sh"},
    "piq":             {"meaning": "PIQ purity",
                        "direction": "higher_is_stronger", "verified": "run_piq.sh --purity-min"},
    "centipede":       {"meaning": "posterior probability of binding",
                        "direction": "higher_is_stronger", "verified": "centipede_sites_to_bed.py"},
    "mscentipede":     {"meaning": "posterior probability of binding",
                        "direction": "higher_is_stronger",
                        "verified": "mscentipede_posterior_to_bed.py"},
    "flr":             {"meaning": "footprint likelihood ratio",
                        "direction": "higher_is_stronger", "verified": "flr_scores_to_bed.py"},
    "hint":            {"meaning": "HINT score (copied from rgt-hint output)",
                        "direction": "higher_is_stronger", "verified": "run_hint.sh"},
    "trail":           {"meaning": "per-base log10 LR, protected vs free",
                        "direction": "higher_is_stronger", "verified": "trail/hsmm.py"},
    # Not guessed — verified against each driver's BED conversion.
    "millipede":       {"meaning": "predicted binding probability",
                        "direction": "higher_is_stronger", "verified": "millipede_join.py"},
    "bindnase":        {"meaning": "predicted binding probability",
                        "direction": "higher_is_stronger", "verified": "bindnase_join.py"},
    "access-atac":     {"meaning": "-log10(p) from FDR BED or pvalue.bw",
                        "direction": "higher_is_stronger", "verified": "access_atac_bed.py"},
    "chrombpnet":      {"meaning": "Fi-NeMo hit coefficient", "direction": "higher_is_stronger",
                        "verified": "finemo_hits_to_bed.py; upstream build_finemo_bed keeps maximum coefficient"},
    "scprinter":       {"meaning": "multi-scale TF binding / attribution score",
                        "direction": "higher_is_stronger", "verified": "scprinter_to_bed.py"},
    "tracebind":       {"meaning": "no score column; BED is chrom, start, end, name",
                        "direction": "no_score",
                        "verified": "tracebind_pipeline.R writes four columns; effect size stays in the RDS"},
}


def log(m: str) -> None:
    sys.stderr.write(f"[finalize] {m}\n")


def rename(c: str, to_style: str) -> str:
    if to_style == "UCSC":
        if c.startswith("chr"):
            return c
        return "chrM" if c == "MT" else "chr" + c
    if c.startswith("chr"):
        return "MT" if c == "chrM" else c[3:]
    return c


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--outdir", required=True)
    p.add_argument("--bed", default="", help="defaults to <outdir>/footprints.bed")
    p.add_argument("--caller", default="")
    p.add_argument("--gzip", action="store_true", help="also write a .gz copy")
    a = p.parse_args()

    outdir = Path(a.outdir)
    bed = Path(a.bed) if a.bed and not a.bed.startswith("{") else outdir / "footprints.bed"
    caller = (a.caller if not a.caller.startswith("{") else "").strip().lower()

    report: dict = {"caller": caller or None, "path": str(bed)}
    if not bed.is_file():
        log(f"ERROR: no results at {bed} — the caller exited without writing footprints")
        report["error"] = "missing footprints.bed"
        qc = assess_footprints([], caller=caller)
        report["qc"] = qc.as_dict()
        (outdir / "footprints.summary.json").write_text(json.dumps(report, indent=2))
        return 3

    rows, malformed = [], 0
    for line in bed.read_text(errors="replace").splitlines():
        if not line.strip() or line.startswith(("#", "track", "browser")):
            continue
        f = line.rstrip("\r").split("\t")
        # Drop trailing empty fields. HINT emits "chrom start end name score . \t"
        # — a trailing tab making a 7th, empty column — and bedtools does not
        # tolerate it: every call errors with "Type checker found wrong number of
        # fields ... Perhaps you have extra TAB at the end of your line?" and
        # returns nothing. That silently breaks any downstream intersect,
        # including this repo's own post-analysis and g-chromVAR, so a caller
        # whose footprints look perfectly fine contributes nothing.
        # Splitting and re-joining is not enough on its own — the empty field
        # survives the round trip — so it has to be removed explicitly.
        while len(f) > 3 and f[-1] == "":
            f.pop()
        if len(f) < 3:
            malformed += 1
            continue
        try:
            s, e = int(f[1]), int(f[2])
        except ValueError:
            malformed += 1
            continue
        if e <= s:
            malformed += 1
            continue
        rows.append([f[0], s, e] + f[3:])

    # --- invert any rename applied to the inputs -------------------------
    marker = outdir / "normalized" / "chrom_rename.json"
    renamed = 0
    if marker.is_file() and rows:
        try:
            info = json.loads(marker.read_text())
            target = info.get("peaks_original_style")
        except (ValueError, OSError):
            target = None
        if target and target != info.get("run_style"):
            for r in rows:
                new = rename(r[0], target)
                if new != r[0]:
                    r[0] = new
                    renamed += 1
            log(f"restored {renamed} row(s) to the {target} naming the inputs used")
            report["chromosome_naming_restored"] = target

    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    with bed.open("w") as fh:
        for r in rows:
            fh.write("\t".join(str(x) for x in r) + "\n")

    report["n_footprints"] = len(rows)
    report["malformed_rows_dropped"] = malformed
    if rows:
        widths = sorted(r[2] - r[1] for r in rows)
        report["median_width"] = widths[len(widths) // 2]
        report["total_bp"] = sum(widths)
        report["chromosomes"] = len({r[0] for r in rows})
    else:
        log("WARNING: the caller produced ZERO footprints. That is a result, but "
            "check the input profile first — a chromosome-naming mismatch or a "
            "depth too low to reject the null both look exactly like this.")
        report["warning"] = "zero footprints"

    qc = assess_footprints(rows, caller=caller, malformed_dropped=malformed)
    report["qc"] = qc.as_dict()
    for issue in qc.issues:
        tag = issue.severity.upper()
        log(f"QC {tag} [{issue.code}]: {issue.message}")
    if qc.recommendation:
        log(f"QC note: {qc.recommendation}")

    sem = SCORE_SEMANTICS.get(caller)
    if sem:
        report["score"] = sem
        if sem["direction"] == score_hooks.LOWER_IS_STRONGER:
            log(f"NOTE: for {caller}, a LOWER column-5 score is a stronger call. "
                f"Sorting descending would rank the weakest calls first.")
        elif sem["direction"] == "no_score":
            log(f"NOTE: {caller} writes no score column — {sem['meaning']}. "
                f"Any threshold on column 5 would be reading a field that is not there.")
    elif caller:
        report["score"] = {"meaning": "unknown", "direction": "unknown",
                           "note": "score semantics not recorded for this caller; "
                                   "do not compare it against another caller's column 5"}

    if a.gzip and rows:
        import gzip as _gz
        with _gz.open(str(bed) + ".gz", "wt") as g:
            for r in rows:
                g.write("\t".join(str(x) for x in r) + "\n")
        report["gzip"] = str(bed) + ".gz"

    (outdir / "footprints.summary.json").write_text(json.dumps(report, indent=2))
    log(f"{len(rows)} footprints"
        + (f", {malformed} malformed row(s) dropped" if malformed else "")
        + f" -> {bed}")
    if qc.status == "fail":
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
