#!/usr/bin/env python3
"""Profile the actual input files and report what they are.

Read-only. Nothing here modifies an input; conversions live in normalize_inputs.py.

WHY THIS EXISTS
---------------
The recommendation request was `{assay, task, depth, priority}` — four fields, all
DECLARED by the user, none MEASURED from the data. That is too thin to rank
callers honestly:

  * "depth: low" is a guess. Whether a footprint is detectable depends on cuts per
    peak base, not on a word. TRAIL's own depth series shows the difference between
    "calls nothing and says so" and "257 calls" is 28k vs 276k reads.
  * "assay: ATAC-seq" is a claim. If the fragment-size profile has no nucleosomal
    ladder it is probably not Tn5 data, and the +4/-5 correction every driver
    applies on that word would be wrong.
  * Nothing in the request says whether the library is paired — which decides
    whether HINT and TOBIAS run in paired mode at all.
  * Nothing says whether chrM survived, so no caller can know whether per-sample
    bias calibration is even possible.
  * Nothing catches a chr1-vs-1 mismatch, which produces zero footprints and no
    error.

So: measure it, report it, and let the recommender contradict the user when the
files disagree with what was declared.
"""

from __future__ import annotations

import argparse
import collections
import gzip
import json
import subprocess
import sys
from pathlib import Path

# chr1 length -> assembly. Unambiguous and costs one line of the .fai / header.
CHR1_LEN = {248956422: "hg38", 249250621: "hg19", 195471971: "mm10",
            195154279: "mm39", 197195432: "mm9"}


def sh(cmd: list[str]) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def head_reads(path: Path, n: int) -> list[str]:
    """First n alignment records, stopping the decompressor once we have them."""
    proc = subprocess.Popen(["samtools", "view", str(path)],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    lines = []
    assert proc.stdout is not None
    for line in proc.stdout:
        lines.append(line.rstrip("\n"))
        if len(lines) >= n:
            break
    proc.stdout.close()
    proc.terminate()
    proc.wait()
    return lines


def detect_format(path: Path) -> str:
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
    except OSError:
        return "missing"
    if head[:4] == b"CRAM":
        return "cram"
    if head[:2] == b"\x1f\x8b":
        try:
            with gzip.open(path, "rb") as fh:
                if fh.read(4) == b"BAM\x01":
                    return "bam"
        except OSError:
            pass
        return "fragments" if "fragment" in path.name.lower() or path.name.endswith(".tsv.gz") else "bed.gz"
    if head[:3] in (b"@HD", b"@SQ"):
        return "sam"
    if "fragment" in path.name.lower():
        return "fragments"
    return "bed"


def chrom_style(names) -> str:
    if not names:
        return "unknown"
    n_chr = sum(1 for c in names if c.startswith("chr"))
    if n_chr == len(names):
        return "UCSC"
    if n_chr == 0:
        return "Ensembl"
    return "mixed"


def count_fragments(path: Path, *, barcodes: bool) -> dict:
    """Full fragment count. Barcodes are collected only for scATAC."""
    out: dict = {"path": str(path), "format": "fragments", "pre_shifted": "4/-5"}
    opener = gzip.open if str(path).endswith(".gz") else open
    n = 0
    seen: set[str] = set()
    try:
        with opener(path, "rt", errors="replace") as fh:
            for line in fh:
                if not line.strip() or line.startswith("#"):
                    continue
                n += 1
                if not barcodes:
                    continue
                fields = line.split("\t")
                if len(fields) < 4:
                    continue
                barcode = fields[3].strip()
                if barcode and barcode != ".":
                    seen.add(barcode)
    except OSError as e:
        out["error"] = str(e)
        return out
    out["n_fragments"] = n
    if barcodes:
        out["n_barcodes"] = len(seen)
    return out


def profile_alignment(path: Path, *, fasta: str | None, max_reads: int,
                      counts_only: bool = False, count_barcodes: bool = False) -> dict:
    out: dict = {"path": str(path), "format": detect_format(path)}
    if out["format"] in ("missing",):
        out["error"] = "file not found"
        return out
    if out["format"] == "fragments":
        if counts_only:
            return count_fragments(path, barcodes=count_barcodes)
        return profile_fragments(path)
    if out["format"] not in ("bam", "cram", "sam"):
        out["error"] = f"not an alignment file (looks like {out['format']})"
        return out

    hdr = sh(["samtools", "view", "-H", str(path)])
    out["coordinate_sorted"] = "SO:coordinate" in hdr
    out["indexed"] = Path(str(path) + ".bai").is_file() or Path(str(path) + ".crai").is_file()

    seqs = []
    for line in hdr.splitlines():
        if line.startswith("@SQ"):
            d = dict(f.split(":", 1) for f in line.split("\t")[1:] if ":" in f)
            if "SN" in d and "LN" in d:
                seqs.append((d["SN"], int(d["LN"])))
    out["n_reference_sequences"] = len(seqs)
    out["chromosomes"] = [s[0] for s in seqs]
    out["chromosome_lengths"] = {s[0]: s[1] for s in seqs}
    out["chromosome_style"] = chrom_style(out["chromosomes"])
    lens = dict(seqs)
    for cand in ("chr1", "1"):
        if cand in lens:
            out["assembly"] = CHR1_LEN.get(lens[cand], f"unknown (chr1={lens[cand]})")
            break

    # Read counts come from the index when there is one: idxstats reads the .bai,
    # whereas counting 2M records means decompressing the whole file.
    if out["indexed"] and out["format"] == "bam":
        total = mito = 0
        for line in sh(["samtools", "idxstats", str(path)]).splitlines():
            f = line.split("\t")
            if len(f) >= 3 and f[0] != "*":
                total += int(f[2])
                if f[0] in ("chrM", "MT", "chrMT", "M"):
                    mito += int(f[2])
        out["mapped_reads"] = total
        out["chrM_reads"] = mito
        out["chrM_fraction"] = round(mito / total, 5) if total else 0.0

    if counts_only:
        if "mapped_reads" not in out:
            out["note_counts"] = "no index — read count not computed (index it for an exact figure)"
        return out

    # Sample the head for read-level facts — enough to settle paired-vs-single and
    # the fragment-size structure. Streamed and closed early: decompressing a 2M
    # read BAM in full to learn its FLAG bits would be absurd.
    sample = head_reads(path, max_reads)
    n_paired = 0
    rlens: collections.Counter = collections.Counter()
    isizes = []
    for line in sample:
        f = line.split("\t")
        if len(f) < 9:
            continue
        flag = int(f[1])
        if flag & 1:
            n_paired += 1
        rlens[len(f[9])] += 1
        t = abs(int(f[8]))
        if 0 < t < 2000:
            isizes.append(t)
    n = len(sample)
    out["reads_sampled"] = n
    if n:
        out["paired_end"] = n_paired > n * 0.5
        out["paired_fraction"] = round(n_paired / n, 4)
        out["modal_read_length"] = rlens.most_common(1)[0][0] if rlens else None
    if "mapped_reads" not in out and n:
        out["mapped_reads"] = None
        out["note_counts"] = "no index — read count not computed (index it for an exact figure)"

    if isizes:
        out["insert_size"] = fragment_structure(isizes)
    return out


def fragment_structure(isizes: list[int]) -> dict:
    """Is this Tn5 data? A Tn5 library has a sub-nucleosomal peak (<100bp) and a
    mono-nucleosomal shoulder near ~200bp. DNase-seq has neither.

    This is what lets the recommender contradict a declared assay — and the assay
    is not cosmetic, it selects the +4/-5 cut correction every driver applies.
    """
    isizes.sort()
    n = len(isizes)
    hist = collections.Counter((s // 10) * 10 for s in isizes)
    sub = sum(v for k, v in hist.items() if k < 100) / n
    mono = sum(v for k, v in hist.items() if 150 <= k <= 250) / n
    di = sum(v for k, v in hist.items() if 300 <= k <= 450) / n
    # What identifies Tn5 is the nucleosomal LADDER — mono- and di-nucleosomal
    # modes stacked above a sub-nucleosomal population — not any single fraction.
    # Requiring sub > 0.25 misfired on ENCODE K562 ATAC (ENCFF534DCE), which is
    # unambiguously Tn5 and sits at sub 24.3% / mono 27.5% / di 15.7%: the ladder
    # is textbook, the one threshold was simply drawn across the middle of it.
    # A di-nucleosomal population is the discriminating feature, because DNase-seq
    # fragment lengths carry no such periodic structure.
    ladder = mono >= 0.10 and di >= 0.04
    return {
        "n": n,
        "median": isizes[n // 2],
        "sub_nucleosomal_fraction": round(sub, 4),
        "mono_nucleosomal_fraction": round(mono, 4),
        "di_nucleosomal_fraction": round(di, 4),
        "nucleosomal_ladder": bool(ladder),
        "tn5_like": bool(ladder or (sub >= 0.35 and mono >= 0.08)),
    }


def profile_fragments(path: Path) -> dict:
    out: dict = {"path": str(path), "format": "fragments"}
    widths, chroms, n = [], [], 0
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt", errors="replace") as fh:
        for line in fh:
            if line.startswith("#"):
                continue
            f = line.split("\t")
            if len(f) < 3:
                continue
            try:
                widths.append(int(f[2]) - int(f[1]))
            except ValueError:
                continue
            if f[0] not in chroms:
                chroms.append(f[0])
            n += 1
            if n >= 200_000:
                break
    out["fragments_sampled"] = n
    out["chromosome_style"] = chrom_style(chroms)
    if widths:
        widths.sort()
        out["insert_size"] = fragment_structure(widths)
    # A CellRanger fragments file is already Tn5-corrected. Saying so here is what
    # stops a driver applying the shift a second time.
    out["pre_shifted"] = "4/-5"
    out["note"] = ("fragment coordinates already carry the +4/-5 correction; "
                   "drivers must not shift again")
    return out


def profile_peaks(path: Path) -> dict:
    out: dict = {"path": str(path), "format": detect_format(path)}
    opener = gzip.open if str(path).endswith(".gz") else open
    widths, chroms, ncol = [], [], collections.Counter()
    try:
        with opener(path, "rt", errors="replace") as fh:
            for line in fh:
                if not line.strip() or line.startswith(("#", "track", "browser")):
                    continue
                f = line.rstrip("\n").split("\t")
                if len(f) < 3:
                    continue
                ncol[len(f)] += 1
                try:
                    widths.append(int(f[2]) - int(f[1]))
                except ValueError:
                    continue
                if f[0] not in chroms:
                    chroms.append(f[0])
    except OSError as e:
        out["error"] = str(e)
        return out
    out["n_peaks"] = len(widths)
    out["columns"] = ncol.most_common(1)[0][0] if ncol else 0
    # g-chromVAR's readNarrowpeaks indexes column 10 and dies on BED3 with
    # "undefined columns selected" — a message that names nothing useful.
    out["is_narrowpeak"] = out["columns"] >= 10
    out["chromosomes"] = list(chroms)
    out["chromosome_style"] = chrom_style(chroms)
    out["n_chromosomes"] = len(chroms)
    if widths:
        widths.sort()
        out["median_width"] = widths[len(widths) // 2]
        out["total_bp"] = sum(widths)
    return out


def cross_check(aln: dict, peaks: dict, fasta_chroms: list[str]) -> list[dict]:
    """Everything that would fail silently rather than loudly."""
    issues = []
    a_names = list(aln.get("chromosomes") or [])
    p_names = list(peaks.get("chromosomes") or [])
    compared = False
    if (a_names and p_names) or (a_names and fasta_chroms):
        compared = True
        assembly = aln.get("assembly") if isinstance(aln.get("assembly"), str) else None
        try:
            from chromosome_compatibility import style_alias_issues
        except ImportError:
            import importlib.util
            compat_path = Path(__file__).resolve().parent / "chromosome_compatibility.py"
            spec = importlib.util.spec_from_file_location(
                "yeti_chromosome_compatibility", compat_path,
            )
            module = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(module)
            style_alias_issues = module.style_alias_issues
        issues.extend(style_alias_issues(
            a_names,
            p_names,
            alignment_lengths=aln.get("chromosome_lengths") or {},
            genome=assembly,
            fasta_names=list(fasta_chroms) if fasta_chroms else None,
        ))
    if not compared:
        issues.append({
            "severity": "warning",
            "field": "chromosome_names",
            "message": (
                "Chromosome names were not available to compare, so a chr prefix "
                "label was not used as a compatibility decision."
            ),
        })
    if aln.get("format") in ("bam", "cram") and not aln.get("coordinate_sorted"):
        issues.append({"severity": "error", "field": "sort_order",
                       "message": (
                           "alignment is not coordinate-sorted; region fetches "
                           "will return nothing even though indexing may succeed. "
                           "Tell the user, then sort with prepare_inputs or samtools sort."
                       ),
                       "fix": "samtools sort (run_prepare_inputs.sh does this)"})
    if aln.get("format") == "bam" and not aln.get("indexed"):
        issues.append({"severity": "warning", "field": "index",
                       "message": "no .bai — random access unavailable",
                       "fix": "samtools index (run_prepare_inputs.sh does this)"})
    if peaks and peaks.get("n_peaks") == 0:
        issues.append({"severity": "error", "field": "peaks",
                       "message": (
                           "peak file parsed to zero usable intervals. "
                           "Tell the user, then re-call peaks with plan_peaks_source "
                           "and run_peak_calling."
                       ),
                       "fix": "plan_peaks_source / run_peak_calling"})
    if peaks and peaks.get("columns", 0) < 10 and peaks.get("n_peaks"):
        issues.append({"severity": "warning", "field": "peaks",
                       "message": f"peaks have {peaks['columns']} columns; g-chromVAR and "
                                  f"summit-based steps need 10",
                       "fix": "run_prepare_inputs.sh synthesises the missing columns"})
    return issues


def reads_in_regions(bam: str, bed: str) -> int | None:
    """Reads actually overlapping the regions, via the index."""
    r = subprocess.run(["samtools", "view", "-c", "-L", bed, bam],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None
    try:
        return int(r.stdout.strip())
    except ValueError:
        return None


def assess_depth(aln: dict, peaks: dict, *, bam_path: str = "",
                 peaks_path: str = "") -> dict:
    """Depth as cuts per peak base — the quantity that actually gates detection.

    A read count alone is meaningless: 2M reads over 300 peaks is deep, over
    150,000 peaks it is not.

    The numerator has to be reads INSIDE the peaks, not the library total. Using
    the total assumes every read landed in a peak, which no genome-wide library
    does. Measured on a scATAC fragment set: 4,855 of 3,252,114 reads fell in the
    peaks — 0.15% — so the total-based figure read 41.7 cuts/bp where the truth
    was 0.062, a 670x overestimate, and it called "high" what is firmly "low".
    TRAIL, scoring the same input, reported 99.9% of region bases undetermined;
    it was right and this was not.

    That mattered beyond the report: recommend_caller substitutes this number for
    the user's declared depth and says it is ranking on the measurement.
    """
    reads = aln.get("mapped_reads")
    out: dict = {"mapped_reads": reads}
    bp = peaks.get("total_bp") if peaks else None
    in_peaks = None
    if bam_path and peaks_path and aln.get("indexed"):
        in_peaks = reads_in_regions(bam_path, peaks_path)
        if in_peaks is not None:
            out["reads_in_peaks"] = in_peaks
            if reads:
                out["fraction_in_peaks"] = round(in_peaks / reads, 5)
    counted = in_peaks if in_peaks is not None else reads
    if counted and bp:
        if in_peaks is None:
            out["note_depth"] = ("counted the whole library, not just reads in peaks "
                                 "(needs an indexed BAM) — this OVERSTATES depth")
        # two cut sites per fragment for paired Tn5 data, one otherwise
        cuts = counted * (2 if aln.get("paired_end") else 1)
        per_bp = cuts / bp
        out["peak_bp"] = bp
        out["cuts_per_peak_bp"] = round(per_bp, 3)
        if per_bp < 0.5:
            b, why = "low", "under ~0.5 cuts/bp most bases cannot reject the null at any protection"
        elif per_bp < 3:
            b, why = "medium", "enough for strong sites; weak footprints will be missed"
        else:
            b, why = "high", "sufficient for per-base inference"
        out["bucket"], out["rationale"] = b, why
    elif counted:
        out["bucket"] = "low" if counted < 5_000_000 else "high"
        out["rationale"] = ("no peaks supplied, so this is a raw read count only — "
                            "supply peaks for a depth estimate that means something")
    else:
        out["bucket"] = None
        out["rationale"] = "read count unavailable (index the BAM)"
    return out


def check_declared_assay(declared: str, aln: dict) -> list[dict]:
    """Contradict the user when the fragment profile disagrees with the claim."""
    if not declared:
        return []
    d = declared.upper().replace("-", "").replace("_", "")
    ins = aln.get("insert_size") or {}
    if not ins.get("n"):
        return []
    tn5_declared = any(k in d for k in ("ATAC", "DEAMINASE"))
    tn5_observed = ins.get("tn5_like")
    if tn5_declared and not tn5_observed:
        return [{"severity": "warning", "field": "assay",
                 "message": f"declared {declared}, but the fragment-size profile has no "
                            f"tagmentation ladder (sub-nucleosomal "
                            f"{ins['sub_nucleosomal_fraction']:.0%}, mono-nucleosomal "
                            f"{ins['mono_nucleosomal_fraction']:.0%}). The +4/-5 Tn5 cut "
                            f"correction is applied on the strength of this label.",
                 "fix": "confirm the assay, or pass --pre-shifted if it was corrected upstream"}]
    if not tn5_declared and tn5_observed and "DNASE" in d:
        return [{"severity": "warning", "field": "assay",
                 "message": f"declared {declared}, but the fragment profile looks Tn5-like "
                            f"(sub-nucleosomal {ins['sub_nucleosomal_fraction']:.0%} + "
                            f"mono-nucleosomal {ins['mono_nucleosomal_fraction']:.0%}). "
                            f"If this is ATAC, no cut correction is being applied and it "
                            f"should be.",
                 "fix": "set assay=ATAC-seq if that is what this is"}]
    return []


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bam", default="")
    p.add_argument("--peaks", default="")
    p.add_argument("--ref-fasta", default="")
    p.add_argument("--assay", default="", help="the DECLARED assay, to check against the data")
    p.add_argument("--max-reads", type=int, default=200_000)
    p.add_argument("--counts-only", action="store_true",
                   help="library size only: BAM idxstats, or a full fragments count")
    p.add_argument("--out", default="", help="write JSON here as well as to stdout")
    a = p.parse_args()
    for k in ("bam", "peaks", "ref_fasta", "assay"):
        if getattr(a, k).startswith("{"):
            setattr(a, k, "")

    if a.counts_only:
        assay_name = (a.assay or "").strip().lower().replace("_", "")
        report = {
            "counts_only": True,
            "alignment": profile_alignment(
                Path(a.bam), fasta=None, max_reads=0, counts_only=True,
                count_barcodes=assay_name in {"scatac", "scatac-seq", "scatacseq"},
            ) if a.bam else {},
            "declared_assay": a.assay or None,
        }
        txt = json.dumps(report, indent=2)
        if a.out:
            Path(a.out).parent.mkdir(parents=True, exist_ok=True)
            Path(a.out).write_text(txt)
        print(txt)
        return 0

    report: dict = {"alignment": {}, "peaks": {}, "reference": {}, "issues": []}
    if a.bam:
        report["alignment"] = profile_alignment(Path(a.bam), fasta=a.ref_fasta or None,
                                                max_reads=a.max_reads)
    if a.peaks:
        report["peaks"] = profile_peaks(Path(a.peaks))

    fchroms: list[str] = []
    if a.ref_fasta and Path(a.ref_fasta).is_file():
        fai = Path(a.ref_fasta + ".fai")
        if fai.is_file():
            rows = [l.split("\t") for l in fai.read_text().splitlines() if l]
            fchroms = [r[0] for r in rows]
            report["reference"] = {"path": a.ref_fasta, "n_sequences": len(fchroms),
                                   "chromosome_style": chrom_style(fchroms), "indexed": True}
            for r in rows:
                if r[0] in ("chr1", "1"):
                    report["reference"]["assembly"] = CHR1_LEN.get(int(r[1]), "unknown")
                    break
        else:
            report["reference"] = {"path": a.ref_fasta, "indexed": False,
                                   "note": "no .fai — run_prepare_inputs.sh will create one"}

    report["issues"] = cross_check(report["alignment"], report["peaks"], fchroms)
    report["issues"] += check_declared_assay(a.assay, report["alignment"])
    report["depth"] = assess_depth(report["alignment"], report["peaks"],
                                   bam_path=a.bam, peaks_path=a.peaks)
    report["declared_assay"] = a.assay or None
    report["blocking"] = any(i["severity"] == "error" for i in report["issues"])

    txt = json.dumps(report, indent=2)
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(txt)
    print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
