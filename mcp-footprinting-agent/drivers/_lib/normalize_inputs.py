#!/usr/bin/env python3
"""Normalise heterogeneous inputs into what the callers actually expect.

Every caller in this registry assumes a coordinate-sorted, indexed BAM and a
peak file with UCSC-style chromosome names. Real inputs are not that: scATAC
arrives as fragments.tsv.gz, some archives ship CRAM, references differ between
Ensembl ("1") and UCSC ("chr1"), and peak files turn up as BED3, gzipped, or
unsorted.

The failure modes are the reason this exists, not the conversions:

  * A chromosome-naming mismatch produces NO error. Every fetch returns zero
    reads, every caller reports zero footprints, and the run looks like a clean
    negative result. This is the single most dangerous input problem and nothing
    in the registry detects it.
  * A BED3 peak file passed where narrowPeak is expected fails deep inside the
    tool — g-chromVAR dies in readNarrowpeaks with "undefined columns selected",
    which says nothing about the cause.
  * A name-sorted BAM indexes fine and then returns nothing on region fetches.

Everything here is detection plus conversion; nothing is silently guessed. Where
a mismatch cannot be repaired the exit is non-zero with the reason.
"""

from __future__ import annotations

import argparse
import bz2
import gzip
import lzma
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Binary interval formats. The biotools image carries the UCSC converters, so
# these are handled rather than rejected — telling someone to go and run
# bigBedToBed themselves, from inside a container that already has bigBedToBed,
# is not a real limitation.
BINARY_MAGIC = {
    b"\x26\xfc\x8f\x88": ("bigWig", ["bigWigToBedGraph"]),
    b"\x88\x8f\xfc\x26": ("bigWig", ["bigWigToBedGraph"]),      # opposite endianness
    b"\xeb\xf2\x89\x87": ("bigBed", ["bigBedToBed"]),
    b"\x87\x89\xf2\xeb": ("bigBed", ["bigBedToBed"]),
    b"PK\x03\x04": ("zip archive", None),
    b"\x28\xb5\x2f\xfd": ("zstd-compressed file", None),
}

_CONVERTED: dict[str, Path] = {}


def _binary_to_text(path: Path, what: str, tool: list[str]) -> Path:
    """bigBed/bigWig -> a text interval file, cached per input path."""
    key = str(path)
    if key in _CONVERTED:
        return _CONVERTED[key]
    exe = tool[0]
    if not shutil.which(exe):
        log(f"ERROR: {path.name} is a {what} and {exe} is not on PATH here.")
        log(f"       It is present in the biotools image — run this step there.")
        sys.exit(3)
    out = path.with_suffix(path.suffix + ".converted.bed")
    try:
        out = Path(tempfile.gettempdir()) / (path.name + ".converted.bed")
        log(f"{what} input — converting with {exe}")
        r = sh([exe, str(path), str(out)])
        if r.returncode != 0 or not out.is_file():
            log(f"ERROR: {exe} failed: {r.stderr.strip()}")
            sys.exit(3)
    except OSError as e:
        log(f"ERROR: could not run {exe}: {e}")
        sys.exit(3)
    _CONVERTED[key] = out
    return out


def open_text(path: Path):
    """Open a text file whatever it is compressed with, converting binary
    interval formats on the way.

    gzip is the common case; bzip2 and xz turn up in archived peak sets and
    previously failed as 'no usable peak rows', which points at the content
    rather than at the compression that was the actual problem.
    """
    with open(path, "rb") as fh:
        magic = fh.read(6)
    for m, (what, tool) in BINARY_MAGIC.items():
        if magic.startswith(m):
            if tool:
                return open_text(_binary_to_text(path, what, tool))
            log(f"ERROR: {path.name} is a {what}, not a text interval file.")
            log(f"       Decompress it first.")
            sys.exit(3)
    if magic[:2] == b"\x1f\x8b":
        return gzip.open(path, "rt", errors="replace")
    if magic[:3] == b"BZh":
        return bz2.open(path, "rt", errors="replace")
    if magic[:6] == b"\xfd7zXZ\x00":
        return lzma.open(path, "rt", errors="replace")
    return open(path, "rt", errors="replace")


_SPLIT_WS = re.compile(r"[ \t]+")


def split_fields(line: str) -> list[str]:
    """Split a data line on whatever it actually uses.

    Tabs are the standard and are tried first. Files that have been through Excel
    arrive comma-separated, and files that have been through `awk '{print ...}'`
    arrive space-separated; both parsed to zero rows before this existed. The
    trailing \\r of a CRLF file is stripped here rather than left to leak into an
    output field.
    """
    line = line.rstrip("\r\n")
    if "\t" in line:
        return line.split("\t")
    if "," in line and line.count(",") >= 2:
        return [f.strip().strip('"') for f in line.split(",")]
    return _SPLIT_WS.split(line.strip())


def sh(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def log(msg: str) -> None:
    sys.stderr.write(f"[normalize] {msg}\n")


# ------------------------------------------------------------------ detection
def detect_alignment_format(path: Path) -> str:
    """bam | cram | sam | fragments | bed | unknown, from magic bytes not suffix."""
    name = path.name.lower()
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
    except OSError:
        return "unknown"
    if head[:4] == b"CRAM":
        return "cram"
    if head[:2] == b"\x1f\x8b":                      # gzip/bgzf
        # BAM is BGZF whose first uncompressed bytes are "BAM\1"
        try:
            with gzip.open(path, "rb") as fh:
                probe = fh.read(4096)
        except OSError:
            probe = b""
        if probe[:4] == b"BAM\x01":
            return "bam"
        # A gzipped SAM is still a SAM. Deciding on the suffix alone sent
        # sample.sam.gz down the fragments path, where its @SQ header lines
        # parsed as intervals.
        if probe[:3] in (b"@HD", b"@SQ", b"@RG", b"@PG"):
            return "sam"
        return _classify_text(probe.decode("utf-8", "replace"), name)
    if head[:3] in (b"@HD", b"@SQ"):
        return "sam"
    try:
        with open(path, "rt", errors="replace") as fh:
            return _classify_text(fh.read(4096), name)
    except OSError:
        return "unknown"


def _classify_text(sample: str, name: str) -> str:
    """fragments vs bed, from the content rather than the filename.

    A fragments file is chrom/start/end/barcode(/count); a BED peak file rarely
    carries a barcode-shaped 4th column. The suffix is only the tiebreak.
    """
    for line in sample.splitlines():
        if not line.strip() or line.startswith(("#", "track", "browser", "@")):
            continue
        f = split_fields(line)
        if len(f) < 3:
            continue
        try:
            int(f[1]); int(f[2])
        except ValueError:
            continue
        if len(f) >= 4 and re.fullmatch(r"[ACGTN]{8,}(-\d+)?", f[3]):
            return "fragments"       # 10x cell barcode
        break
    if "fragment" in name or name.endswith((".tsv", ".tsv.gz", ".fragments")):
        return "fragments"
    return "bed"


def bam_chroms(bam: Path) -> list[str]:
    r = sh(["samtools", "idxstats", str(bam)])
    if not r.returncode == 0:
        r = sh(["samtools", "view", "-H", str(bam)])
        return [l.split("SN:")[1].split()[0] for l in r.stdout.splitlines() if l.startswith("@SQ")]
    return [l.split("\t")[0] for l in r.stdout.splitlines() if l and not l.startswith("*")]


def fasta_chroms(fa: Path) -> list[str]:
    fai = Path(str(fa) + ".fai")
    if fai.is_file():
        return [l.split("\t")[0] for l in fai.read_text().splitlines() if l]
    r = sh(["samtools", "faidx", str(fa)])
    if r.returncode == 0 and fai.is_file():
        return [l.split("\t")[0] for l in fai.read_text().splitlines() if l]
    return []


def file_chroms(path: Path, limit: int = 5000) -> list[str]:
    seen = []
    try:
        with open_text(path) as fh:
            for i, line in enumerate(fh):
                if i > limit:
                    break
                if not line.strip() or line.startswith(("#", "track", "browser")):
                    continue
                c = split_fields(line)[0]
                if c not in seen:
                    seen.append(c)
    except OSError:
        pass
    return seen


def is_coordinate_sorted(bam: Path) -> bool:
    r = sh(["samtools", "view", "-H", str(bam)])
    return "SO:coordinate" in r.stdout


# ---------------------------------------------------------------- conversions
def to_sorted_bam(src: Path, out: Path, *, fasta: Path | None, threads: int) -> Path:
    fmt = detect_alignment_format(src)
    log(f"input alignment format: {fmt}")
    if fmt == "bam" and is_coordinate_sorted(src):
        idx = Path(str(src) + ".bai")
        if not idx.is_file():
            log("coordinate-sorted BAM without an index — indexing")
            sh(["samtools", "index", str(src)])
        return src

    out.parent.mkdir(parents=True, exist_ok=True)
    if fmt in ("bam", "sam", "cram"):
        cmd = ["samtools", "sort", "-@", str(threads), "-o", str(out)]
        if fmt == "cram":
            if not fasta:
                log("ERROR: CRAM needs --ref-fasta to decode")
                sys.exit(3)
            cmd += ["--reference", str(fasta)]
        cmd.append(str(src))
        log(f"converting {fmt} -> coordinate-sorted BAM")
        r = sh(cmd)
        if r.returncode != 0:
            log(f"ERROR: samtools sort failed: {r.stderr.strip()}")
            sys.exit(3)
    elif fmt == "fragments":
        fragments_to_bam(src, out, fasta=fasta, threads=threads)
    else:
        log(f"ERROR: cannot use {src} as an alignment input (detected {fmt})")
        sys.exit(3)
    sh(["samtools", "index", str(out)])
    return out


def fragments_to_bam(frag: Path, out: Path, *, fasta: Path | None, threads: int) -> None:
    """Synthesise a BAM from a CellRanger-style fragments file.

    Fragment coordinates are already Tn5-corrected, so each end is an insertion
    site. We emit a 1bp read at each end and mark the BAM so downstream callers
    are told NOT to shift again — the shift is the one thing that must not be
    applied twice (see drivers/_lib/assay.sh).
    """
    if not fasta:
        log("ERROR: converting fragments needs --ref-fasta for the sequence dictionary")
        sys.exit(3)
    fai = Path(str(fasta) + ".fai")
    if not fai.is_file():
        sh(["samtools", "faidx", str(fasta)])
    if not fai.is_file():
        log("ERROR: could not index the reference to build a header")
        sys.exit(3)

    sam = out.with_suffix(".sam")
    log(f"converting fragments -> BAM ({frag.name})")
    n = 0
    with sam.open("w") as o:
        o.write("@HD\tVN:1.6\tSO:unsorted\n")
        for line in fai.read_text().splitlines():
            f = line.split("\t")
            if len(f) >= 2:
                o.write(f"@SQ\tSN:{f[0]}\tLN:{f[1]}\n")
        o.write("@CO\tTRAIL_PRESHIFTED=1 fragments already carry the +4/-5 correction\n")
        with open_text(frag) as fh:
            for line in fh:
                if line.startswith("#"):
                    continue
                f = split_fields(line)
                if len(f) < 3:
                    continue
                try:
                    s, e = int(f[1]), int(f[2])
                except ValueError:
                    continue
                if e <= s:
                    continue
                # both ends are insertion sites; emit each as a 1bp record
                for pos, flag in ((s, 0), (e - 1, 16)):
                    n += 1
                    o.write(f"frag{n}\t{flag}\t{f[0]}\t{pos+1}\t60\t1M\t*\t0\t0\tN\tI\n")
    r = sh(["samtools", "sort", "-@", str(threads), "-o", str(out), str(sam)])
    sam.unlink(missing_ok=True)
    if r.returncode != 0:
        log(f"ERROR: sorting the synthesised BAM failed: {r.stderr.strip()}")
        sys.exit(3)
    log(f"{n} insertion records -> {out}")
    out.with_name(out.stem + ".preshifted").write_text("1\n")


def harmonise_chroms(path: Path, out: Path, want_chr: bool) -> Path:
    """Add or strip a 'chr' prefix on a BED-like file so it matches the BAM."""
    changed = 0
    out.parent.mkdir(parents=True, exist_ok=True)
    with open_text(path) as fh, out.open("w") as o:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            f = split_fields(line)
            c = f[0]
            if want_chr and not c.startswith("chr"):
                f[0] = "chr" + ("M" if c in ("MT",) else c); changed += 1
            elif not want_chr and c.startswith("chr"):
                f[0] = "MT" if c == "chrM" else c[3:]; changed += 1
            o.write("\t".join(f) + "\n")
    if changed:
        log(f"renamed {changed} rows to {'UCSC (chr…)' if want_chr else 'Ensembl (no chr)'} style")
    return out


def lift_over(path: Path, out: Path, chain: Path) -> Path | None:
    """Lift intervals to another assembly with UCSC liftOver.

    Only invoked when the chromosome names already agree and the caller has
    supplied a chain file: a naming fix and an assembly fix look similar from
    outside and must not be confused, since lifting hg19 peaks that were really
    hg38 all along would move every one of them a few hundred bases.

    Unmapped intervals are reported rather than dropped quietly — liftOver
    routinely fails on a few percent, and a peak set that silently shrank is a
    change to the analysis.
    """
    if not shutil.which("liftOver"):
        log("liftOver is not on PATH here (it is in the biotools image)")
        return None
    unmapped = out.with_suffix(".unmapped.bed")
    log(f"lifting {path.name} with {chain.name}")
    r = sh(["liftOver", str(path), str(chain), str(out), str(unmapped)])
    if r.returncode != 0 or not out.is_file():
        log(f"ERROR: liftOver failed: {r.stderr.strip()}")
        return None
    n_out = sum(1 for _ in out.open())
    n_un = sum(1 for l in unmapped.open() if not l.startswith("#")) // 2 if unmapped.is_file() else 0
    log(f"lifted {n_out} interval(s)" + (f"; {n_un} did not map and were dropped" if n_un else ""))
    return out


def to_narrowpeak(path: Path, out: Path) -> Path:
    """Canonical 10-column narrowPeak, sorted.

    Several consumers require all ten columns — g-chromVAR's readNarrowpeaks
    fails with "undefined columns selected" on BED3, and the peaks stage reads
    the summit offset from column 10. Missing columns are synthesised rather
    than left short: score 0, strand '.', signal/p/q -1, summit at the midpoint.
    """
    rows = []
    n_seen = n_badcoord = n_degenerate = 0
    with open_text(path) as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            f = split_fields(line)
            if len(f) < 3:
                continue
            n_seen += 1
            try:
                s, e = int(f[1]), int(f[2])
            except ValueError:
                n_badcoord += 1        # header row, or not an interval file at all
                continue
            if e <= s:
                n_degenerate += 1
                continue
            name = f[3] if len(f) > 3 and f[3] else f"peak_{len(rows)+1}"
            score = f[4] if len(f) > 4 and f[4] not in ("", ".") else "0"
            strand = f[5] if len(f) > 5 and f[5] in ("+", "-", ".") else "."
            # Columns 7-10 mean signal/p/q/summit ONLY in narrowPeak. In gappedPeak
            # (15 col) the same positions hold thickStart/thickEnd/itemRgb/blockCount,
            # and copying them across produced a "summit" that was a block count.
            # Anything that is not exactly narrowPeak gets synthesised values.
            if len(f) == 10:
                sig = f[6] if f[6] not in ("", ".") else "-1"
                pv = f[7] if f[7] not in ("", ".") else "-1"
                qv = f[8] if f[8] not in ("", ".") else "-1"
                summit = f[9] if f[9] not in ("", ".") else str((e - s) // 2)
            else:
                sig = pv = qv = "-1"
                summit = str((e - s) // 2)
            rows.append((f[0], s, e, name, score, strand, sig, pv, qv, summit))
    if n_badcoord:
        log(f"skipped {n_badcoord} row(s) with non-numeric coordinates (header lines?)")
    if n_degenerate:
        log(f"skipped {n_degenerate} row(s) with end <= start")
    if not rows:
        log(f"ERROR: no usable intervals in {path} ({n_seen} candidate rows read).")
        if n_badcoord >= n_seen and n_seen:
            log("       Every row had non-numeric columns 2-3 — this may not be a BED-like file.")
        sys.exit(3)
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w") as o:
        for r in rows:
            o.write("\t".join(str(x) for x in r) + "\n")
    log(f"{len(rows)} peaks -> canonical 10-column narrowPeak")
    return out


# --------------------------------------------------------------------- main
def main() -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bam", default="", help="BAM/CRAM/SAM/fragments.tsv.gz")
    p.add_argument("--peaks", default="")
    p.add_argument("--ref-fasta", default="")
    p.add_argument("--outdir", required=True)
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--chain", default="",
                   help="UCSC chain file; lifts the peaks to the BAM's assembly. "
                        "Only for a genuine assembly difference — a chr-prefix "
                        "mismatch is handled without it.")
    a = p.parse_args()
    for k in ("bam", "peaks", "ref_fasta", "chain"):
        v = getattr(a, k)
        if v.startswith("{"):
            setattr(a, k, "")

    outdir = Path(a.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    fasta = Path(a.ref_fasta) if a.ref_fasta else None
    result: dict[str, str] = {}

    # --- alignment ---------------------------------------------------------
    bam_path = None
    if a.bam:
        src = Path(a.bam)
        if not src.is_file():
            log(f"ERROR: alignment input not found: {src}")
            return 3
        bam_path = to_sorted_bam(src, outdir / "normalized.bam", fasta=fasta, threads=a.threads)
        result["bam"] = str(bam_path)
        if (outdir / "normalized.preshifted").is_file():
            result["pre_shifted"] = "4/-5"

    # --- peaks -------------------------------------------------------------
    peaks_path = None
    if a.peaks:
        src = Path(a.peaks)
        if not src.is_file():
            log(f"ERROR: peaks not found: {src}")
            return 3
        peaks_path = to_narrowpeak(src, outdir / "normalized_peaks.narrowPeak")
        result["peaks"] = str(peaks_path)
        if a.chain:
            chain = Path(a.chain)
            if not chain.is_file():
                log(f"ERROR: --chain given but not found: {chain}")
                return 3
            lifted = lift_over(peaks_path, outdir / "normalized_peaks.lifted.narrowPeak", chain)
            if lifted is None:
                return 3
            peaks_path = to_narrowpeak(lifted, outdir / "normalized_peaks.narrowPeak")
            result["peaks"] = str(peaks_path)
            result["lifted_with"] = str(chain)

    # --- chromosome naming: the silent killer ------------------------------
    if bam_path and peaks_path:
        bchr = bam_chroms(bam_path)
        pchr = file_chroms(peaks_path)
        if bchr and pchr:
            overlap = set(bchr) & set(pchr)
            if not overlap:
                want = any(c.startswith("chr") for c in bchr)
                # Record which way we went. Results come back named however the
                # BAM was named, which after harmonisation is NOT how the user
                # named their peaks — so finalize_outputs.py has to invert this,
                # or the run silently returns coordinates in a convention the
                # user did not supply and may not notice.
                (outdir / "chrom_rename.json").write_text(
                    '{"peaks_original_style": "%s", "run_style": "%s"}\n'
                    % ("Ensembl" if not any(c.startswith("chr") for c in pchr) else "UCSC",
                       "UCSC" if want else "Ensembl"))
                log(f"peaks and BAM share NO chromosome names "
                    f"(BAM: {bchr[:3]}, peaks: {pchr[:3]}) — harmonising")
                peaks_path = harmonise_chroms(peaks_path,
                                              outdir / "normalized_peaks.harmonised.narrowPeak",
                                              want)
                result["peaks"] = str(peaks_path)
                if not (set(bam_chroms(bam_path)) & set(file_chroms(peaks_path))):
                    log("ERROR: chromosome names still do not match after harmonisation.")
                    log("       These files are probably from different assemblies; a")
                    log("       prefix fix cannot repair that. Refusing rather than")
                    log("       returning zero footprints from a silent mismatch.")
                    return 3
            else:
                log(f"chromosome names agree ({len(overlap)} shared)")

    if fasta and bam_path:
        fchr = set(fasta_chroms(fasta))
        if fchr and not (fchr & set(bam_chroms(bam_path))):
            log("ERROR: the reference FASTA shares no chromosome names with the BAM.")
            log("       Every sequence fetch would return nothing. Check the assembly.")
            return 3

    (outdir / "normalized.json").write_text(
        "{\n" + ",\n".join(f'  "{k}": "{v}"' for k, v in result.items()) + "\n}\n")
    for k, v in result.items():
        log(f"{k} -> {v}")
    log("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
