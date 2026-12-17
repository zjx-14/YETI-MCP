"""Cap MEME / JASPAR motif libraries to the first N motifs (max_motifs smoke scope)."""

from __future__ import annotations

from pathlib import Path


def detect_motif_format(text: str) -> str:
    head = text.lstrip()[:2000]
    if head.startswith("MEME version") or "\nMOTIF " in text or head.startswith("MOTIF "):
        return "meme"
    if ">" in head:
        return "jaspar"
    return "unknown"


def cap_meme_text(text: str, max_motifs: int) -> tuple[str, int, int]:
    """Keep header + first ``max_motifs`` MOTIF blocks. Returns (text, kept, total)."""
    if max_motifs <= 0:
        n = sum(1 for line in text.splitlines() if line.startswith("MOTIF "))
        return text, n, n
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    kept = 0
    total = 0
    in_motif = False
    for line in lines:
        if line.startswith("MOTIF "):
            total += 1
            if kept >= max_motifs:
                in_motif = False
                continue
            kept += 1
            in_motif = True
            out.append(line)
            continue
        if in_motif or kept == 0:
            # header (before first MOTIF) or body of a kept motif
            if kept == 0 and line.startswith("MOTIF "):
                continue
            if kept == 0 or in_motif:
                out.append(line)
    return "".join(out), kept, total


def cap_jaspar_text(text: str, max_motifs: int) -> tuple[str, int, int]:
    """Keep first ``max_motifs`` JASPAR ``>`` records."""
    if max_motifs <= 0:
        n = sum(1 for line in text.splitlines() if line.startswith(">"))
        return text, n, n
    out: list[str] = []
    kept = 0
    total = 0
    keep = False
    for line in text.splitlines(keepends=True):
        if line.startswith(">"):
            total += 1
            keep = kept < max_motifs
            if keep:
                kept += 1
                out.append(line)
            continue
        if keep:
            out.append(line)
    return "".join(out), kept, total


def cap_motif_file(src: Path, dst: Path, max_motifs: int) -> dict[str, int | str]:
    """Write a capped motif library. ``max_motifs<=0`` copies unchanged."""
    text = src.read_text(encoding="utf-8", errors="replace")
    fmt = detect_motif_format(text)
    if max_motifs <= 0:
        dst.write_text(text, encoding="utf-8")
        n = (
            sum(1 for line in text.splitlines() if line.startswith("MOTIF "))
            if fmt == "meme"
            else sum(1 for line in text.splitlines() if line.startswith(">"))
        )
        return {"format": fmt, "kept": n, "total": n, "capped": False}
    if fmt == "meme":
        capped, kept, total = cap_meme_text(text, max_motifs)
    elif fmt == "jaspar":
        capped, kept, total = cap_jaspar_text(text, max_motifs)
    else:
        raise ValueError(f"unsupported motif format for capping: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(capped, encoding="utf-8")
    return {"format": fmt, "kept": kept, "total": total, "capped": True, "max_motifs": max_motifs}
