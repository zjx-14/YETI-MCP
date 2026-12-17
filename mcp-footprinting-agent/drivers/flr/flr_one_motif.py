"""
Python port of data prep from ``flr_one_motif.R``: peaks/FIMO/BAM/FASTA → work_dir tables + fasta.fa.
Mixture EM remains in R (``MixtureModel.r`` / ``flr_mixture_fit.R`` inside the FLR container).
"""

from __future__ import annotations

import csv
import gzip
from collections import defaultdict
from pathlib import Path
from typing import IO, Any

import numpy as np
import pysam

from run_env import FlrRunEnv


def _write_failure(work: Path, msg: str) -> None:
    work.mkdir(parents=True, exist_ok=True)
    (work / "flr_failure_reason.txt").write_text(
        msg.replace("\t", " ").replace("\r", " ").replace("\n", " "),
        encoding="utf-8",
    )


def _open_text(path: Path) -> IO[str]:
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", newline="")
    return path.open("r", encoding="utf-8", newline="")


def _read_peaks_bed(path: Path) -> tuple[list[tuple[str, int, int]], list[tuple[str, int, int]]]:
    """Return (peakbed_raw 0-based start for record-keeping unused), peakbed_use 1-based inclusive."""
    raw3: list[tuple[str, int, int]] = []
    with _open_text(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("track") or line.startswith("browser"):
                continue
            p = line.split("\t")
            if len(p) < 3:
                continue
            chrom, s, e = p[0], int(p[1]), int(p[2])
            raw3.append((chrom, s, e))
    peakbed_use = [(c, s + 1, e) for c, s, e in raw3]
    return raw3, peakbed_use


def _peaks_by_chrom(peakbed_use: list[tuple[str, int, int]]) -> dict[str, list[tuple[int, int]]]:
    d: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for c, s, e in peakbed_use:
        d[c].append((s, e))
    for c in d:
        d[c].sort(key=lambda x: x[0])
    return d


def _read_chip_peaks_for_tf(path: Path, tf_name: str) -> list[tuple[str, int, int]]:
    """Return 1-based inclusive peaks for ``tf_name`` (BED col4, case-insensitive)."""
    tf_key = tf_name.strip().upper()
    if not tf_key:
        return []
    out: list[tuple[str, int, int]] = []
    with _open_text(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or line.startswith("track") or line.startswith("browser"):
                continue
            p = line.split("\t")
            if len(p) < 4:
                continue
            if p[3].strip().upper() != tf_key:
                continue
            chrom, s, e = p[0], int(p[1]), int(p[2])
            out.append((chrom, s + 1, e))
    return out


def _tf_name_from_fimo_path(fimo_path: Path, fimo_root: Path) -> str:
    """Standard FIMO layout: ``<root>/<TF>/<accession>/fimo.tsv``."""
    try:
        rel = fimo_path.resolve().relative_to(fimo_root.resolve())
        parts = rel.parts
        if len(parts) >= 3:
            return parts[0]
    except ValueError:
        pass
    return fimo_path.parent.parent.name


def _resolve_train_peakbed(
    env: FlrRunEnv,
    *,
    fimo_path: Path,
) -> tuple[list[tuple[str, int, int]], str | None]:
    """
    Build mixture ``peakbed`` (1-based inclusive) for Pos_Ind / Neg_Ind labeling.

    Returns (peakbed_use, error_message).
    """
    mode = str(getattr(env, "flr_train_peaks", "dhs") or "dhs").strip().lower()
    if mode == "dhs":
        _, peakbed_use = _read_peaks_bed(Path(env.peak))
        return peakbed_use, None

    chip_path = str(getattr(env, "flr_chip_bed", "") or "").strip()
    if not chip_path:
        return [], "flr_chip_bed missing (train_peaks=chip)"
    tf_name = _tf_name_from_fimo_path(fimo_path, Path(env.fimo_in_abs))
    peakbed_use = _read_chip_peaks_for_tf(Path(chip_path), tf_name)
    if not peakbed_use:
        return [], f"No ChIP peaks for TF {tf_name!r} in {chip_path}"
    return peakbed_use, None


def _motif_overlaps_peaks(chrom: str, s: int, e: int, peaks: list[tuple[int, int]]) -> bool:
    """1-based inclusive motif [s,e]; peaks sorted by start."""
    for ps, pe in peaks:
        if ps > e:
            break
        if pe >= s:
            return True
    return False


def _read_fimo_table(path: Path) -> tuple[list[str], list[list[str]]]:
    with _open_text(path) as f:
        reader = csv.reader(f, delimiter="\t")
        rows = list(reader)
    if not rows:
        return [], []
    header = [c.lstrip("#").strip() for c in rows[0]]
    cn = [x.lower() for x in header]
    def idx(name: str) -> int:
        try:
            return cn.index(name.lower())
        except ValueError:
            return -1

    im, iseq, ist, ien, istr = idx("motif_id"), idx("sequence_name"), idx("start"), idx("stop"), idx("strand")
    isc = idx("score")
    need = [im, iseq, ist, ien, istr]
    if any(x < 0 for x in need):
        raise ValueError("fimo.tsv must have motif_id, sequence_name, start, stop, strand (MEME FIMO)")

    data: list[list[str]] = []
    for r in rows[1:]:
        if not r or all(not c.strip() for c in r):
            continue
        c0 = r[0].strip() if r else ""
        if c0.startswith("#"):
            continue
        if len(r) <= max(need):
            continue
        data.append(r)
    return header, data


def _fimo_arrays(
    data: list[list[str]],
    im: int,
    iseq: int,
    ist: int,
    ien: int,
    istr: int,
    isc: int,
) -> dict[str, Any]:
    motif_id: list[str] = []
    seqn: list[str] = []
    st: list[int] = []
    en: list[int] = []
    strand: list[str] = []
    score: list[float] = []
    for r in data:
        try:
            s0, e0 = int(r[ist]), int(r[ien])
        except (ValueError, IndexError):
            continue
        if s0 > e0:
            continue
        motif_id.append(str(r[im]))
        seqn.append(str(r[iseq]))
        st.append(s0)
        en.append(e0)
        strand.append(str(r[istr]) if istr < len(r) else "*")
        if isc >= 0 and isc < len(r) and str(r[isc]).strip():
            try:
                score.append(float(r[isc]))
            except ValueError:
                score.append(0.0)
        else:
            score.append(0.0)
    return {
        "motif_id": motif_id,
        "seqn": seqn,
        "st": st,
        "en": en,
        "strand": strand,
        "score": score,
    }


def _resolve_flr_atac_shifts(env: FlrRunEnv) -> tuple[int, int]:
    plus_s = str(getattr(env, "flr_atac_shift_plus", "") or "").strip()
    minus_s = str(getattr(env, "flr_atac_shift_minus", "") or "").strip()
    if plus_s and minus_s:
        return int(plus_s), int(minus_s)
    legacy = int(env.flr_atac_shift or "0")
    return legacy, legacy


def _cut_pos_1based(
    read: pysam.AlignedSegment,
    *,
    assay: str,
    atac_shift_plus: int,
    atac_shift_minus: int,
) -> int:
    if read.is_reverse:
        cp = read.reference_end
        if assay.upper() == "ATAC":
            cp += atac_shift_minus
    else:
        cp = read.reference_start + 1
        if assay.upper() == "ATAC":
            cp += atac_shift_plus
    return cp


def _select_top_scoring_indices(scores: list[float], max_sites: int) -> list[int]:
    """Return sorted row indices keeping top ``max_sites`` by FIMO score (ties: lower index first)."""
    if max_sites <= 0 or len(scores) <= max_sites:
        return list(range(len(scores)))
    order = sorted(range(len(scores)), key=lambda j: (-scores[j], j))
    return sorted(order[:max_sites])


def _subset_fimo_rows(
    indices: list[int],
    *,
    tf_chr: list[str],
    tf_st: list[int],
    tf_en: list[int],
    motif_id: list[str],
    seqn: list[str],
    strand: list[str],
    score: list[float],
) -> tuple[list[str], list[int], list[int], list[str], list[str], list[str], list[float]]:
    return (
        [tf_chr[i] for i in indices],
        [tf_st[i] for i in indices],
        [tf_en[i] for i in indices],
        [motif_id[i] for i in indices],
        [seqn[i] for i in indices],
        [strand[i] for i in indices],
        [score[i] for i in indices],
    )


def prepare_flr_motif_workspace(env: FlrRunEnv, fimo_path: Path, work: Path) -> int:
    """
    Build tf_bed.tsv, peakbed.tsv, cuts.tsv, motif_meta.tsv, fasta.fa, padlen.txt under ``work``.
    Returns 0 on success; non-zero exit codes match legacy ``flr_one_motif.R``.
    """
    padlen = int(env.flr_padlen)
    if padlen < 1:
        padlen = 25
    max_sites = int((env.flr_max_motif_sites or "0").strip() or "0")
    assay = env.flr_assay
    atac_shift_plus, atac_shift_minus = _resolve_flr_atac_shifts(env)

    ref_fa = Path(env.ref)
    bam_path = Path(env.bam)
    peak_bed = Path(env.peak)
    chrom_allow_path = Path(env.chrom_allow) if env.chrom_allow and env.flr_filter_to_bam_chroms == "1" else None

    work.mkdir(parents=True, exist_ok=True)
    (work / "padlen.txt").write_text(f"{padlen}\n", encoding="utf-8")

    if not Path(f"{ref_fa}.fai").is_file():
        _write_failure(work, "Reference .fai missing (samtools faidx)")
        return 4
    bai_ok = (bam_path.parent / f"{bam_path.name}.bai").is_file()
    if not bai_ok and bam_path.suffix == ".bam":
        stem = bam_path.name[: -len(".bam")]
        bai_ok = (bam_path.parent / f"{stem}.bai").is_file()
    if not bai_ok:
        _write_failure(work, "BAM index .bai missing")
        return 5

    candidate_filter = str(getattr(env, "flr_candidate_filter", "dhs") or "dhs").strip().lower()

    try:
        train_peakbed, train_err = _resolve_train_peakbed(env, fimo_path=fimo_path)
    except Exception as e:
        _write_failure(work, f"train peakbed failed: {e}")
        return 4
    if train_err:
        _write_failure(work, train_err)
        return 7

    train_peaks_bc = _peaks_by_chrom(train_peakbed)
    with open(work / "peakbed.tsv", "w", encoding="utf-8", newline="") as pf:
        w = csv.writer(pf, delimiter="\t", lineterminator="\n")
        for c, s, e in train_peakbed:
            w.writerow([c, s, e])

    dhs_peaks_bc: dict[str, list[tuple[int, int]]] | None = None
    if candidate_filter == "dhs":
        try:
            _, dhs_peakbed = _read_peaks_bed(peak_bed)
        except Exception as e:
            _write_failure(work, f"DHS peak BED read failed: {e}")
            return 4
        dhs_peaks_bc = _peaks_by_chrom(dhs_peakbed)

    try:
        header, fimo_rows = _read_fimo_table(fimo_path)
    except Exception as e:
        _write_failure(work, f"FIMO read failed: {e}")
        return 3

    cn = [x.lower() for x in [c.lstrip("#").strip() for c in (header or [])]]

    def _col(name: str) -> int:
        try:
            return cn.index(name.lower())
        except ValueError:
            return -1

    im = _col("motif_id")
    iseq = _col("sequence_name")
    ist = _col("start")
    ien = _col("stop")
    istr = _col("strand")
    isc = _col("score")
    if any(x < 0 for x in (im, iseq, ist, ien, istr)):
        _write_failure(work, "fimo.tsv missing required MEME columns")
        return 3

    ar = _fimo_arrays(fimo_rows, im, iseq, ist, ien, istr, isc)
    n0 = len(ar["st"])
    if n0 < 1:
        _write_failure(work, "No FIMO rows after filtering")
        return 3

    allow: set[str] | None = None
    if chrom_allow_path and chrom_allow_path.is_file():
        lines = [ln.strip() for ln in chrom_allow_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if lines:
            allow = set(lines)

    keep_idx: list[int] = []
    for i in range(n0):
        if allow is not None and ar["seqn"][i] not in allow:
            continue
        keep_idx.append(i)

    if not keep_idx:
        _write_failure(work, "No FIMO rows after chrom allowlist")
        return 3

    tf_chr = [ar["seqn"][i] for i in keep_idx]
    tf_st = [ar["st"][i] for i in keep_idx]
    tf_en = [ar["en"][i] for i in keep_idx]
    motif_id = [ar["motif_id"][i] for i in keep_idx]
    seqn = [ar["seqn"][i] for i in keep_idx]
    strand = [ar["strand"][i] for i in keep_idx]
    score = [ar["score"][i] for i in keep_idx]

    if candidate_filter == "dhs" and dhs_peaks_bc is not None:
        ol_keep: list[int] = []
        for i in range(len(tf_chr)):
            plist = dhs_peaks_bc.get(tf_chr[i], [])
            if _motif_overlaps_peaks(tf_chr[i], tf_st[i], tf_en[i], plist):
                ol_keep.append(i)
        if not ol_keep:
            _write_failure(work, "No FIMO sites overlap DHS peaks (candidate_filter=dhs)")
            return 7
        tf_chr = [tf_chr[i] for i in ol_keep]
        tf_st = [tf_st[i] for i in ol_keep]
        tf_en = [tf_en[i] for i in ol_keep]
        motif_id = [motif_id[i] for i in ol_keep]
        seqn = [seqn[i] for i in ol_keep]
        strand = [strand[i] for i in ol_keep]
        score = [score[i] for i in ol_keep]

    top_idx = _select_top_scoring_indices(score, max_sites)
    tf_chr, tf_st, tf_en, motif_id, seqn, strand, score = _subset_fimo_rows(
        top_idx,
        tf_chr=tf_chr,
        tf_st=tf_st,
        tf_en=tf_en,
        motif_id=motif_id,
        seqn=seqn,
        strand=strand,
        score=score,
    )

    pos_keep: list[int] = []
    for i in range(len(tf_chr)):
        plist = train_peaks_bc.get(tf_chr[i], [])
        if _motif_overlaps_peaks(tf_chr[i], tf_st[i], tf_en[i], plist):
            pos_keep.append(i)
    if not pos_keep:
        tf_label = _tf_name_from_fimo_path(fimo_path, Path(env.fimo_in_abs))
        train_mode = str(getattr(env, "flr_train_peaks", "dhs") or "dhs").strip().lower()
        peak_kind = "DHS peaks" if train_mode == "dhs" else "TF ChIP peaks"
        _write_failure(work, f"No FIMO sites overlap {peak_kind} for {tf_label!r} (need Pos_Ind for EM)")
        return 7

    n = len(tf_chr)
    tf_len = [tf_en[i] - tf_st[i] + 1 for i in range(n)]
    if len(set(tf_len)) != 1:
        _write_failure(
            work,
            "All motif rows must have the same motif width after FIMO; got: " + ",".join(str(x) for x in sorted(set(tf_len))),
        )
        return 3
    w_win = 2 * padlen + tf_len[0]

    wstart = [tf_st[i] - padlen for i in range(n)]
    wend = [tf_en[i] + padlen for i in range(n)]

    fa = pysam.FastaFile(str(ref_fa))
    try:
        with open(work / "fasta.fa", "w", encoding="utf-8") as out:
            for i in range(n):
                chrom = tf_chr[i]
                ws, we = wstart[i], wend[i]
                seq = fa.fetch(chrom, ws - 1, we)
                hdr = f">{i + 1}|{chrom}|{ws}-{we}|{i + 1}"
                out.write(hdr + "\n" + seq + "\n")
    finally:
        fa.close()

    cuts = np.zeros((n, w_win), dtype=np.float64)
    bam = pysam.AlignmentFile(str(bam_path), "rb")
    try:
        for i in range(n):
            chrom = tf_chr[i]
            ws, we = wstart[i], wend[i]
            for read in bam.fetch(chrom, ws - 1, we):
                if read.is_unmapped:
                    continue
                cp = _cut_pos_1based(
                    read,
                    assay=assay,
                    atac_shift_plus=atac_shift_plus,
                    atac_shift_minus=atac_shift_minus,
                )
                if cp < ws or cp > we:
                    continue
                off = cp - ws + 1
                if 1 <= off <= w_win:
                    cuts[i, off - 1] += 1.0
    finally:
        bam.close()

    with open(work / "tf_bed.tsv", "w", encoding="utf-8", newline="") as tf:
        w = csv.writer(tf, delimiter="\t", lineterminator="\n")
        for i in range(n):
            w.writerow([tf_chr[i], tf_st[i], tf_en[i]])

    np.savetxt(work / "cuts.tsv", cuts, delimiter="\t", fmt="%.0f")

    with open(work / "motif_meta.tsv", "w", encoding="utf-8", newline="") as mf:
        mw = csv.writer(mf, delimiter="\t", lineterminator="\n")
        mw.writerow(["motif_id", "sequence_name", "motif_start", "motif_end", "strand", "score_fimo"])
        for i in range(n):
            mw.writerow([motif_id[i], seqn[i], tf_st[i], tf_en[i], strand[i], score[i]])

    return 0
