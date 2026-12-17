#!/usr/bin/env python3
"""Neph fp2012 cleavage cuts and the per-base depth vector.

Matches committed pipeline fa2921f:

- DNase 5' cuts: ``romulus_bam_to_cuts`` (plus = start, minus = end - 1).
- Tn5 cuts: ``_write_tn5_cuts_bed`` (plus = start + plus, minus = end + minus).
  Raw ATAC / deaminase use +4/-5. Cell Ranger +4/-5 (PRESHIFT45) uses 0/0,
  which is the scATAC pair from ``resolve_atac_cuts_shifts``.
- Pileup sums duplicate 1 bp sites (``.`` depth counts as 1).
- The vector prints one depth per genomic base from coordinate 0, including
  the leading zeros. The older ``bedops -c | cut -f5`` path is not used.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "_lib"))
from assay_shift import normalize_assay  # noqa: E402


def interval_shifts(assay: str | None) -> tuple[int, int]:
    """``(plus, minus)`` for ``_write_tn5_cuts_bed`` (minus applies to exclusive end)."""
    kind = normalize_assay(assay)
    if kind == "UNRESOLVED":
        raise ValueError(f"assay {assay!r} is unresolved. DNASE was not assumed.")
    if kind in ("ATAC", "SCATAC", "DEAMINASE"):
        return 4, -5
    if kind == "PRESHIFT45":
        return 0, 0
    if kind == "PRESHIFT44":
        # No pipeline input class. Half-open residual from assay_bam_offset.
        return 0, -2
    return 0, -1


def cuts_from_bamtobed(lines: list[str], *, plus: int, minus: int) -> list[str]:
    """Strand-specific 1 bp cuts. Rows that leave the contig are dropped."""
    out: list[str] = []
    for line in lines:
        fields = line.rstrip("\n").split("\t")
        if len(fields) < 6:
            continue
        chrom, start_s, end_s, strand = fields[0], fields[1], fields[2], fields[5]
        try:
            start, end = int(start_s), int(end_s)
        except ValueError:
            continue
        if strand == "+":
            cut = start + plus
        elif strand == "-":
            cut = end + minus
        else:
            continue
        if cut < 0:
            continue
        out.append(f"{chrom}\t{cut}\t{cut + 1}\t.\t1\t{strand}")
    return out


def pileup_bed(lines: list[str]) -> list[str]:
    """Sum col5 at duplicate intervals. Empty or ``.`` depth counts as 1."""
    order: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    depth: dict[tuple[str, str, str], float] = {}
    for line in lines:
        fields = line.rstrip("\n").split("\t")
        if len(fields) < 3:
            continue
        key = (fields[0], fields[1], fields[2])
        raw = fields[4] if len(fields) > 4 else "1"
        if raw in ("", "."):
            value = 1.0
        else:
            try:
                value = float(raw)
            except ValueError:
                value = 1.0
        if key not in seen:
            seen.add(key)
            order.append(key)
            depth[key] = 0.0
        depth[key] += value
    rows: list[str] = []
    for chrom, start, end in order:
        score = depth[(chrom, start, end)]
        text = str(int(score)) if score == int(score) else str(score)
        rows.append(f"{chrom}\t{start}\t{end}\t.\t{text}\t.")
    return rows


def cleavage_vector(lines: list[str]) -> list[str]:
    """One depth per base from genomic 0. Line i is position i."""
    out: list[str] = []
    pos = 0
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("track"):
            continue
        fields = stripped.split("\t")
        if len(fields) < 3:
            continue
        try:
            start, end = int(fields[1]), int(fields[2])
        except ValueError:
            continue
        if end <= start:
            continue
        if start < pos:
            start = pos
            if end <= start:
                continue
        raw = fields[4] if len(fields) > 4 else "1"
        depth = "1" if raw in ("", ".") else raw
        if pos < start:
            out.extend(["0"] * (start - pos))
            pos = start
        span = end - start
        out.extend([depth] * span)
        pos = end
    return out


def _read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) < 1 or args[0] not in {"cuts", "pileup", "vector"}:
        print(
            "usage: cleavage_vector.py cuts --assay A --in BED --out BED"
            " | pileup --in BED --out BED | vector --in BED --out TXT",
            file=sys.stderr,
        )
        return 2
    mode = args.pop(0)
    opts: dict[str, str] = {}
    i = 0
    while i < len(args):
        if args[i].startswith("--") and i + 1 < len(args):
            opts[args[i][2:]] = args[i + 1]
            i += 2
        else:
            print(f"unknown arg: {args[i]}", file=sys.stderr)
            return 2
    src = Path(opts.get("in") or "")
    dest = Path(opts.get("out") or "")
    if not src.is_file() or not opts.get("out"):
        print("cuts/pileup/vector need --in and --out", file=sys.stderr)
        return 2
    lines = _read_lines(src)
    if mode == "cuts":
        plus, minus = interval_shifts(opts.get("assay"))
        written = cuts_from_bamtobed(lines, plus=plus, minus=minus)
    elif mode == "pileup":
        written = pileup_bed(lines)
    else:
        written = cleavage_vector(lines)
    dest.parent.mkdir(parents=True, exist_ok=True)
    text = ("\n".join(written) + "\n") if written else ""
    dest.write_text(text, encoding="utf-8")
    print(f"[neph] {mode}: {len(written)} rows -> {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
