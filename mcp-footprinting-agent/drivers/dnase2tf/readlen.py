"""PeakSeq merlen (read length) inference from BAM records."""

from __future__ import annotations

from collections import Counter


class ReadlenInferenceError(ValueError):
    """Could not infer a trustworthy PeakSeq read length from BAM."""


# Below this, inferred merlen is almost always a bedpetobam CIGAR=1M artifact.
MIN_TRUSTED_INFERRED_READLEN = 10

# PeakSeq merlen sanity upper bound (typical Illumina read lengths).
MAX_TRUSTED_READLEN = 200


def parse_cigar_match_len(cigar: str) -> int:
    """Sum of M (match) operations in a CIGAR string."""
    if not cigar or cigar == "*":
        return 0
    total = 0
    i = 0
    while i < len(cigar):
        j = i
        while j < len(cigar) and cigar[j].isdigit():
            j += 1
        if j > i and j < len(cigar) and cigar[j] == "M":
            total += int(cigar[i:j])
        i = j + 1
    return total


def tally_sam_line(
    fields: list[str],
    *,
    min_len: int,
    seq_len: Counter[int],
    tlen_all: Counter[int],
    tlen_star: Counter[int],
    cigar_m: Counter[int],
) -> None:
    """Update counters from one SAM alignment line (≥11 fields)."""
    if len(fields) < 11:
        return
    seq = fields[9]
    if seq != "*" and len(seq) >= min_len:
        seq_len[len(seq)] += 1
    try:
        t = abs(int(fields[8]))
    except ValueError:
        t = 0
    if t >= min_len:
        tlen_all[t] += 1
        if seq == "*":
            tlen_star[t] += 1
    m = parse_cigar_match_len(fields[5])
    if m >= min_len:
        cigar_m[m] += 1


def _mode(counter: Counter[int]) -> tuple[int, int]:
    if not counter:
        return 0, 0
    length, count = counter.most_common(1)[0]
    return int(length), int(count)


def infer_peakseq_readlen(
    seq_len: Counter[int],
    tlen_all: Counter[int],
    tlen_star: Counter[int],
    cigar_m: Counter[int],
    *,
    min_len: int = 6,
    min_trusted: int = MIN_TRUSTED_INFERRED_READLEN,
    min_evidence: int = 100,
) -> tuple[int, str]:
    """Infer PeakSeq merlen from pre-tallied SAM counters.

    Priority (first tier with enough evidence wins):
      1. SEQ length mode — real reads (bulk DNase/ATAC).
      2. |TLEN| mode among SEQ='*' rows — bedpetobam pseudo-BAM (scATAC pe_bulk).
      3. |TLEN| mode among all rows — rare bulk BAM without SEQ.
      4. CIGAR M-sum mode — last resort; ignores values below *min_trusted*.

    Returns (readlen, source_label).
    """
    rl, n = _mode(seq_len)
    if rl >= min_trusted and n >= min_evidence:
        return rl, "SEQ"

    rl, n = _mode(tlen_star)
    if rl >= min_trusted and n >= min_evidence:
        return rl, "TLEN_SEQ_STAR"

    rl, n = _mode(tlen_all)
    if rl >= min_trusted and n >= min_evidence:
        return rl, "TLEN"

    rl, n = _mode(cigar_m)
    if rl >= min_trusted and n >= min_evidence:
        return rl, "CIGAR_M"

    raise ReadlenInferenceError(
        "Could not infer PeakSeq read length from BAM "
        f"(need mode ≥ {min_trusted} with ≥ {min_evidence} reads). "
        "For pseudo-BAM with SEQ='*', TLEN mode is used automatically when present. "
        "Override with peakseq_readlen in sample or [tools.dnase2tf] only if needed."
    )


def infer_peakseq_readlen_from_sam_lines(
    lines: list[str],
    *,
    min_len: int = 6,
    min_trusted: int = MIN_TRUSTED_INFERRED_READLEN,
    min_evidence: int = 100,
) -> tuple[int, str]:
    """Convenience wrapper for tests and CLI."""
    seq_len: Counter[int] = Counter()
    tlen_all: Counter[int] = Counter()
    tlen_star: Counter[int] = Counter()
    cigar_m: Counter[int] = Counter()
    for line in lines:
        if not line.strip() or line.startswith("@"):
            continue
        tally_sam_line(
            line.rstrip("\n").split("\t"),
            min_len=min_len,
            seq_len=seq_len,
            tlen_all=tlen_all,
            tlen_star=tlen_star,
            cigar_m=cigar_m,
        )
    return infer_peakseq_readlen(
        seq_len,
        tlen_all,
        tlen_star,
        cigar_m,
        min_len=min_len,
        min_trusted=min_trusted,
        min_evidence=min_evidence,
    )
