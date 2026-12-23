#!/usr/bin/env python3
"""Build peak MPBS metrics when metrics.json is missing.

An MPBS is a FIMO motif site that overlaps a sample peak. Each site is labeled
by ChIP overlap for that TF. The score is the signal at that site on the
caller's wig, bigWig, or bedGraph when this run wrote one. A footprint BED is
used only when no track is present. An existing metrics.json with status ok
is left unchanged.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import random
import statistics
from collections import defaultdict
from pathlib import Path

N_POS_MIN = 50
_TIE_SEED = 0
_LOWER = {"wellington"}
_PRESENCE = {"tracebind"}


def _open(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open(encoding="utf-8", errors="replace")


def _bed_rows(path: Path):
    with _open(path) as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
            except ValueError:
                continue
            if end < start:
                start, end = end, start
            yield parts[0], start, end, parts


def load_intervals(path: Path, *, tf: str | None = None, score: bool = False) -> dict[str, list]:
    want = tf.upper() if tf else None
    by_chr: dict[str, list] = defaultdict(list)
    for chrom, start, end, parts in _bed_rows(path):
        name = parts[3].strip() if len(parts) > 3 else ""
        if want is not None:
            token = name.split("_")[0].split("-")[0].upper()
            if name.upper() != want and token != want:
                continue
        if score:
            value = None
            if len(parts) > 4:
                try:
                    value = float(parts[4])
                except ValueError:
                    value = None
            by_chr[chrom].append((start, end, 1.0 if value is None else value, value is not None))
        else:
            by_chr[chrom].append((start, end))
    for chrom in by_chr:
        by_chr[chrom].sort()
    return by_chr


def _hits_peak(start: int, end: int, peaks: list[tuple[int, int]], ptr: int) -> tuple[bool, int]:
    while ptr < len(peaks) and peaks[ptr][1] <= start:
        ptr += 1
    j = ptr
    while j < len(peaks) and peaks[j][0] < end:
        if peaks[j][1] > start:
            return True, ptr
        j += 1
    return False, ptr


def _best_score(start: int, end: int, hits: list, ptr: int, *, lower: bool) -> tuple[float | None, int, bool]:
    while ptr < len(hits) and hits[ptr][1] <= start:
        ptr += 1
    j = ptr
    best = None
    numeric = False
    while j < len(hits) and hits[j][0] < end:
        if hits[j][1] > start:
            value, is_num = hits[j][2], hits[j][3]
            numeric = numeric or is_num
            if best is None:
                best = value
            elif lower:
                best = min(best, value)
            else:
                best = max(best, value)
        j += 1
    if best is None:
        return None, ptr, numeric
    return float(best), ptr, numeric


def fimo_sites(
    root: Path,
    tf: str,
    peaks: dict[str, list],
    allowed_accessions: set[str] | None = None,
) -> list[tuple[str, int, int]]:
    tf_dir = root / tf
    if not tf_dir.is_dir():
        matches = [p for p in root.iterdir() if p.is_dir() and p.name.upper() == tf.upper()]
        tf_dir = matches[0] if matches else tf_dir
    if not tf_dir.is_dir():
        return []
    paths = list(tf_dir.glob("*/fimo.tsv")) + list(tf_dir.glob("*/fimo.tsv.gz"))
    if allowed_accessions:
        paths = [p for p in paths if p.parent.name.upper() in allowed_accessions]
    if not paths and (tf_dir / "fimo.tsv").is_file():
        if not allowed_accessions or tf_dir.name.upper() in allowed_accessions:
            paths = [tf_dir / "fimo.tsv"]
    parsed: list[tuple[str, int, int]] = []
    seen: set[tuple[str, int, int]] = set()
    for path in paths:
        with _open(path) as fh:
            for line in fh:
                raw = line.strip()
                if not raw or raw.startswith("#"):
                    continue
                parts = raw.split("\t")
                if parts[0] in {"motif_id", "fimo"} or not parts[0][:1].isalnum():
                    continue
                if len(parts) < 5:
                    continue
                chrom = parts[2]
                try:
                    start = int(parts[3]) - 1
                    end = int(parts[4])
                except ValueError:
                    continue
                if end < start:
                    start, end = end, start
                key = (chrom, start, end)
                if key in seen:
                    continue
                seen.add(key)
                parsed.append(key)
    parsed.sort()
    sites: list[tuple[str, int, int]] = []
    ptrs: dict[str, int] = defaultdict(int)
    for chrom, start, end in parsed:
        hit, ptrs[chrom] = _hits_peak(start, end, peaks.get(chrom, []), ptrs[chrom])
        if hit:
            sites.append((chrom, start, end))
    return sites


def _average_precision(labels: list[int], scores: list[float]) -> float | None:
    total = sum(labels)
    if not labels or total == 0:
        return None
    pairs = list(zip(scores, labels))
    pairs.sort(key=lambda item: -item[0])
    rng = random.Random(_TIE_SEED)
    i = 0
    while i < len(pairs):
        j = i + 1
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        if j - i > 1:
            block = pairs[i:j]
            rng.shuffle(block)
            pairs[i:j] = block
        i = j
    tp = fp = 0
    ap = 0.0
    for _score, label in pairs:
        if label:
            tp += 1
            ap += tp / (tp + fp)
        else:
            fp += 1
    return ap / total


def wig_rank(raw: float) -> float:
    """Match the benchmark WIG rank: negative scores flip, probabilities become -log10."""
    if raw < 0:
        return -raw
    if raw == 0:
        return 0.0
    if raw <= 1.0:
        return -math.log10(raw)
    return raw


def find_track(root: Path) -> tuple[Path | None, str]:
    """Prefer the calling track written beside this run's footprints."""
    if not root.is_dir():
        return None, ""
    groups = (
        ("wig", ("*calling_signal.wig", "*Footprints.wig", "*.wig")),
        ("bigwig", ("*.bw", "*.bigwig", "*.bigWig")),
        ("bedgraph", ("detect.bedgraph", "*.bedgraph")),
    )
    for kind, patterns in groups:
        hits: list[Path] = []
        for pattern in patterns:
            hits.extend(path for path in root.rglob(pattern) if path.is_file())
        if hits:
            hits.sort(key=lambda path: (
                0 if "calling_signal" in path.name or "Footprints" in path.name else 1,
                str(path),
            ))
            return hits[0], kind
    return None, ""


def load_wig_intervals(path: Path) -> dict[str, list]:
    by_chr: dict[str, list] = defaultdict(list)
    chrom = None
    start = None
    step = 1
    span = 1
    variable = False
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            text = line.strip()
            if not text or text.startswith(("track", "#", "browser")):
                continue
            if text.startswith(("fixedStep", "variableStep")):
                fields = {}
                for token in text.replace("\t", " ").split()[1:]:
                    if "=" in token:
                        key, value = token.split("=", 1)
                        fields[key] = value
                chrom = fields.get("chrom")
                start = int(float(fields.get("start", "1"))) - 1
                step = int(float(fields.get("step", "1")))
                span = int(float(fields.get("span", "1")))
                variable = text.startswith("variableStep")
                continue
            if chrom is None or start is None:
                continue
            parts = text.split()
            try:
                if variable:
                    pos = int(float(parts[0])) - 1
                    value = float(parts[-1])
                    by_chr[chrom].append((pos, pos + span, wig_rank(value), True))
                else:
                    value = float(parts[-1])
                    by_chr[chrom].append((start, start + span, wig_rank(value), True))
                    start += step
            except (ValueError, IndexError):
                continue
    for name in by_chr:
        by_chr[name].sort()
    return by_chr


def load_bedgraph_intervals(path: Path) -> dict[str, list]:
    fdr = path.name == "detect.bedgraph"
    by_chr: dict[str, list] = defaultdict(list)
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 4:
                continue
            try:
                start, end = int(parts[1]), int(parts[2])
                raw = float(parts[7] if fdr and len(parts) > 7 else parts[3])
            except ValueError:
                continue
            if fdr:
                score = 300.0 if raw <= 0 else (-math.log10(raw) if raw < 1 else 0.0)
            else:
                score = raw
            by_chr[parts[0]].append((start, end, score, True))
    for name in by_chr:
        by_chr[name].sort()
    return by_chr


def open_bigwig(path: Path):
    try:
        import pyBigWig
    except ImportError as exc:
        raise SystemExit(
            f"[mpbs] {path.name} is a bigWig and pyBigWig is not installed"
        ) from exc
    handle = pyBigWig.open(str(path))
    if handle is None:
        raise SystemExit(f"[mpbs] could not open {path}")
    return handle


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


def already_ok(path: Path) -> bool:
    if not path.is_file():
        return False
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    return rec.get("status") == "ok"


def build_metrics(
    *,
    peaks: Path,
    fimo_root: Path,
    chip_bed: Path,
    tf_list: Path,
    footprint_bed: Path,
    caller: str,
    sample: str,
    track_root: Path | None = None,
    motif_accessions: Path | None = None,
    calling_signal_wig: Path | None = None,
) -> dict:
    peak_iv = load_intervals(peaks)
    root = track_root or footprint_bed.parent
    track_path, track_kind = find_track(root)
    if calling_signal_wig and calling_signal_wig.is_file():
        track_path, track_kind = calling_signal_wig, "wig"
    track_iv: dict[str, list] = {}
    bigwig = None
    if track_kind == "wig" and track_path:
        track_iv = load_wig_intervals(track_path)
    elif track_kind == "bedgraph" and track_path:
        track_iv = load_bedgraph_intervals(track_path)
    elif track_kind == "bigwig" and track_path:
        bigwig = open_bigwig(track_path)
    else:
        track_iv = load_intervals(footprint_bed, score=True)
    names = []
    for line in tf_list.read_text(encoding="utf-8", errors="replace").splitlines():
        name = line.strip()
        if name and not name.startswith("#"):
            names.append(name)
    allow_ma = None
    if motif_accessions and motif_accessions.is_file():
        allow_ma = set()
        for line in motif_accessions.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip().split("#", 1)[0].strip()
            if s and not s.lower().startswith("accession"):
                allow_ma.add(s.upper())
    key = caller.strip().lower()
    method_label = caller
    if key == "hint" and track_kind == "wig" and track_path and "calling_signal" in track_path.name:
        method_label = "RGT-HINT-MPBS-TC"
    lower = key in _LOWER and track_kind not in {"wig", "bigwig", "bedgraph"}
    presence = key in _PRESENCE and not track_kind
    per_tf = []
    all_y: list[int] = []
    all_s: list[float] = []
    numeric = track_kind in {"wig", "bigwig", "bedgraph"}
    try:
        for tf in names:
            sites = fimo_sites(fimo_root, tf, peak_iv, allowed_accessions=allow_ma)
            if not sites:
                continue
            chip = load_intervals(chip_bed, tf=tf)
            labels: list[int] = []
            scores: list[float] = []
            ptrs: dict[str, int] = defaultdict(int)
            chip_ptrs: dict[str, int] = defaultdict(int)
            for chrom, start, end in sites:
                bound, chip_ptrs[chrom] = _hits_peak(start, end, chip.get(chrom, []), chip_ptrs[chrom])
                if bigwig is not None:
                    try:
                        raw = bigwig.stats(chrom, start, end, type="max")[0]
                    except Exception:
                        raw = None
                    raw = 0.0 if raw is None else float(raw)
                else:
                    raw, ptrs[chrom], is_num = _best_score(
                        start, end, track_iv.get(chrom, []), ptrs[chrom], lower=lower)
                    numeric = numeric or is_num
                    if raw is None:
                        raw = 0.0
                    elif presence or not is_num:
                        raw = 1.0
                    elif lower and raw < 0:
                        raw = -raw
                labels.append(1 if bound else 0)
                scores.append(float(raw))
            ap = _average_precision(labels, scores)
            n_bound = sum(labels)
            per_tf.append({
                "tf": tf,
                "auprc": None if ap is None else round(ap, 6),
                "n_sites": len(sites),
                "n_bound": n_bound,
            })
            all_y.extend(labels)
            all_s.extend(scores)
    finally:
        if bigwig is not None:
            bigwig.close()
    # Bound sites only. A TF below N_POS_MIN is omitted. If none qualify, the
    # median stays unset rather than falling back to every scored TF.
    ranked = [
        row["auprc"]
        for row in per_tf
        if row["auprc"] is not None and row["n_bound"] >= N_POS_MIN
    ]
    global_ap = _average_precision(all_y, all_s)
    ctcf = next((row for row in per_tf if row["tf"].upper() == "CTCF"), {})
    if track_kind and track_path:
        source = f"{track_kind}:{track_path.name}"
        note = (
            f"Scored FIMO sites inside peaks from {track_path.name}. "
            "RGT-HINT, Wellington, ChromBPNet, TOBIAS, ACCESS, Footprint-tools, and scPrinter "
            "use a wig, bigWig, or bedGraph. Site-table callers fall back to the footprint BED."
        )
    else:
        source = "footprint_presence" if presence or not numeric else "footprint_bed_score"
        if lower and source == "footprint_bed_score":
            source = "footprint_bed_score_lower_is_stronger"
        note = (
            "No wig, bigWig, or bedGraph was in this run, so scores come from the footprint BED. "
            "CENTIPEDE, MILLIPEDE, PIQ, FLR, msCentipede, and BinDNase are site tables."
        )
    return {
        "method": method_label,
        "sample": sample,
        "status": "ok" if per_tf else "empty",
        "score_source": source,
        "track": str(track_path) if track_path else "",
        "peaks_bed": str(peaks),
        "note": note,
        "peak": {
            "auprc_median_n50": None if not ranked else round(_median(ranked), 6),
            "auprc_global": None if global_ap is None else round(global_ap, 6),
            "n_sites": len(all_y),
            "n_bound": sum(all_y),
        },
        "ctcf": {"auprc": ctcf.get("auprc")},
        "auprc_per_tf_median_n50": None if not ranked else round(_median(ranked), 6),
        "auprc_global": None if global_ap is None else round(global_ap, 6),
        "per_tf": per_tf,
        "auprc_tiebreak": "random_score_v1",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peaks", required=True)
    parser.add_argument("--fimo-root", required=True)
    parser.add_argument("--chip-bed", required=True)
    parser.add_argument("--tf-list", required=True)
    parser.add_argument("--footprint-bed", required=True)
    parser.add_argument("--outdir", required=True)
    parser.add_argument("--caller", default="")
    parser.add_argument("--sample", default="")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--motif-accessions", default="")
    parser.add_argument("--calling-signal-wig", default="")
    args = parser.parse_args()
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    dest = outdir / "metrics.json"
    if not args.force and already_ok(dest):
        print(f"[mpbs] metrics already present ({dest}); not regenerating")
        return 0
    for label, raw in (
        ("peaks", args.peaks),
        ("fimo-root", args.fimo_root),
        ("chip-bed", args.chip_bed),
        ("tf-list", args.tf_list),
        ("footprint-bed", args.footprint_bed),
    ):
        if not raw or raw.startswith("{"):
            print(f"[mpbs] --{label} is required to build a missing peak MPBS table", flush=True)
            return 2
    ma_path = Path(args.motif_accessions) if args.motif_accessions and not args.motif_accessions.startswith("{") else None
    wig_path = (
        Path(args.calling_signal_wig)
        if args.calling_signal_wig and not args.calling_signal_wig.startswith("{")
        else None
    )
    payload = build_metrics(
        peaks=Path(args.peaks),
        fimo_root=Path(args.fimo_root),
        chip_bed=Path(args.chip_bed),
        tf_list=Path(args.tf_list),
        footprint_bed=Path(args.footprint_bed),
        caller=args.caller or "caller",
        sample=args.sample or Path(args.outdir).name,
        motif_accessions=ma_path,
        calling_signal_wig=wig_path,
    )
    dest.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"[mpbs] wrote {dest} status={payload['status']} sites={payload['peak']['n_sites']}")
    return 0 if payload["status"] == "ok" else 4


if __name__ == "__main__":
    raise SystemExit(main())
