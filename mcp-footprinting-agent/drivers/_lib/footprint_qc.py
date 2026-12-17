"""Heuristic QC for caller footprints.bed (length, count, BED shape).

Used by finalize_outputs.py on every run and by check_footprint_quality MCP tool.
Rules mirror post-analysis width notes (TF ~8–30 bp; ACCESS broken calls ~1–3 bp).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Sequence

# Callers expected to emit TF-scale intervals (not whole nucleosomes).
_TF_NARROW_CALLERS = frozenset({
    "hint", "wellington", "dnase2tf", "footprint-tools", "neph", "trail",
    "access-atac", "millipede", "bindnase", "flr", "piq", "centipede",
    "mscentipede",
})

# Callers where wider intervals are normal.
_WIDE_OK_CALLERS = frozenset({
    "chrombpnet", "scprinter", "tobias", "tracebind",
})

_SCORE_EXPECTED = frozenset(_TF_NARROW_CALLERS | _WIDE_OK_CALLERS) - {"tracebind"}


@dataclass
class QcIssue:
    severity: str  # fail | warn
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"severity": self.severity, "code": self.code, "message": self.message}


@dataclass
class FootprintQcResult:
    status: str  # ok | warn | fail
    issues: list[QcIssue] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    recommendation: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "issues": [i.as_dict() for i in self.issues],
            "metrics": self.metrics,
            "recommendation": self.recommendation,
        }


def _width_stats(widths: Sequence[int]) -> dict[str, Any]:
    if not widths:
        return {"n": 0}
    ws = sorted(widths)
    n = len(ws)
    c = Counter(ws)
    tiny = sum(v for w, v in c.items() if w <= 3)
    return {
        "n": n,
        "median_width": ws[n // 2],
        "mean_width": round(sum(ws) / n, 2),
        "min_width": ws[0],
        "max_width": ws[-1],
        "p90_width": ws[int(0.9 * (n - 1))],
        "frac_width_le_3": round(tiny / n, 4),
        "top_widths": c.most_common(6),
    }


def _bed_format_issues(rows: Sequence[Sequence[Any]]) -> list[QcIssue]:
    issues: list[QcIssue] = []
    bad_chr = 0
    for r in rows:
        chrom = str(r[0]).strip()
        if not chrom:
            bad_chr += 1
    if bad_chr:
        issues.append(QcIssue(
            "warn", "empty_chromosome",
            f"{bad_chr} row(s) with empty chromosome field",
        ))
    return issues


def assess_footprints(
    rows: Sequence[Sequence[Any]],
    *,
    caller: str = "",
    malformed_dropped: int = 0,
    score_expected: bool | None = None,
) -> FootprintQcResult:
    """Return QC verdict from parsed BED rows (chrom, start, end, *rest)."""
    caller_key = (caller or "").strip().lower()
    widths = [int(r[2]) - int(r[1]) for r in rows]
    metrics = _width_stats(widths)
    metrics["malformed_rows_dropped"] = int(malformed_dropped)
    metrics["n_chromosomes"] = len({str(r[0]) for r in rows}) if rows else 0

    issues: list[QcIssue] = []
    issues.extend(_bed_format_issues(rows))

    if malformed_dropped > 0:
        frac = malformed_dropped / max(1, malformed_dropped + len(rows))
        sev = "fail" if frac > 0.1 else "warn"
        issues.append(QcIssue(
            sev, "malformed_bed_rows",
            f"{malformed_dropped} malformed line(s) dropped while parsing BED",
        ))

    if not rows:
        issues.append(QcIssue(
            "fail", "zero_footprints",
            "No valid footprint intervals — check inputs, peaks, and chromosome naming",
        ))
        return FootprintQcResult(
            status="fail",
            issues=issues,
            metrics=metrics,
            recommendation="Re-run Q-table prep (plan_peaks_source, plan_cut_shift) before trusting evaluate.",
        )

    n = len(rows)
    if n < 50:
        issues.append(QcIssue(
            "warn", "very_low_count",
            f"Only {n} footprints — may be too sparse for per-TF metrics",
        ))
    elif n < 500 and caller_key in _TF_NARROW_CALLERS:
        issues.append(QcIssue(
            "warn", "low_count",
            f"{n} footprints is low for a de novo TF caller",
        ))

    med = int(metrics.get("median_width") or 0)
    frac_le3 = float(metrics.get("frac_width_le_3") or 0.0)
    p90 = int(metrics.get("p90_width") or med)

    expect_score = score_expected
    if expect_score is None:
        expect_score = caller_key in _SCORE_EXPECTED
    if expect_score and rows:
        missing_score = 0
        for r in rows:
            if len(r) < 5:
                missing_score += 1
                continue
            tok = str(r[4]).strip()
            if not tok or tok == ".":
                missing_score += 1
                continue
            try:
                float(tok)
            except ValueError:
                missing_score += 1
        if missing_score:
            frac_m = missing_score / n
            sev = "fail" if frac_m > 0.5 else "warn"
            issues.append(QcIssue(
                sev, "missing_or_invalid_score",
                f"{missing_score}/{n} intervals lack a numeric BED column-5 score",
            ))

    if caller_key in _TF_NARROW_CALLERS or caller_key == "":
        # Per-base FDR fragments (~1–3 bp) vs TF-scale (~8–30 bp).
        if med <= 5 and frac_le3 >= 0.45:
            narrow_msg = (
                f"Median width {med} bp with {frac_le3:.0%} intervals ≤3 bp — "
                "typical of per-base FDR fragments, not TF footprints (~8–30 bp)."
            )
            if caller_key == "access-atac":
                issues.append(QcIssue(
                    "warn", "access_atac_narrow_official_calling",
                    narrow_msg
                    + " Benchmark keeps pinellolab extend(5) commented (paper/upstream parity); "
                    "deaminase often looks like this — compare assay, do not enable extend.",
                ))
            else:
                issues.append(QcIssue(
                    "fail", "tf_footprint_too_narrow",
                    narrow_msg,
                ))
        elif med <= 5:
            issues.append(QcIssue(
                "warn", "narrow_median_width",
                f"Median width {med} bp is unusually narrow for TF-scale footprints",
            ))
        elif med >= 120 and caller_key not in _WIDE_OK_CALLERS:
            issues.append(QcIssue(
                "warn", "wide_median_width",
                f"Median width {med} bp is nucleosome-scale — verify peaks and assay shifts",
            ))
        if caller_key == "access-atac" and med < 8 and p90 < 15:
            issues.append(QcIssue(
                "warn", "access_atac_narrow_width",
                f"ACCESS-ATAC median {med} bp / p90 {p90} bp — ATAC/DNase often ~8–11 bp; "
                "deaminase may be narrower under official get_footprints (extend(5) commented).",
            ))

    status = "ok"
    if any(i.severity == "fail" for i in issues):
        status = "fail"
    elif any(i.severity == "warn" for i in issues):
        status = "warn"

    rec = ""
    if status == "fail":
        rec = (
            "Do not run evaluate or report these footprints as TF calls until the "
            "caller output is fixed. Use check_footprint_quality / analyze_footprints."
        )
    elif status == "warn":
        rec = "Review warnings; consider analyze_footprints for assay-appropriate specificity."
    if caller_key == "access-atac":
        rec = (
            "For ACCESS-ATAC / deaminase, run analyze_footprints(assay='deaminase') — "
            "centre vs flank C→T edit rate vs matched control, not cut-site density."
        )

    return FootprintQcResult(status=status, issues=issues, metrics=metrics, recommendation=rec)


def assess_from_summary(summary: dict[str, Any]) -> FootprintQcResult | None:
    """Re-build a minimal verdict when only footprints.summary.json exists."""
    if summary.get("qc"):
        qc = summary["qc"]
        return FootprintQcResult(
            status=str(qc.get("status", "ok")),
            issues=[
                QcIssue(i["severity"], i["code"], i["message"])
                for i in qc.get("issues", [])
            ],
            metrics=dict(qc.get("metrics") or {}),
            recommendation=str(qc.get("recommendation") or ""),
        )
    n = int(summary.get("n_footprints") or 0)
    if n == 0:
        return assess_footprints([], caller=str(summary.get("caller") or ""))
    med = summary.get("median_width")
    if med is None:
        return None
    # Without raw rows, only count / median heuristics.
    fake_rows = [[ "chr1", 0, int(med) ]] * n
    return assess_footprints(
        fake_rows,
        caller=str(summary.get("caller") or ""),
        malformed_dropped=int(summary.get("malformed_rows_dropped") or 0),
    )
