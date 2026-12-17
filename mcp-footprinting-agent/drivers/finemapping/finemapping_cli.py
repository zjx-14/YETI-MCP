#!/usr/bin/env python3
"""SuSiE fine-mapping from GWAS summary statistics — CLI, runs inside biotools.

Port of the per-locus path in utils/finemapping.py, producing the PIP BED that the
g-chromVAR stage consumes. Per locus, exactly what the pipeline does:

    z-scores for the locus            z column, else beta/se
    SNP extract list                  ids present in the reference .bim
    vendor/run_block.sh               plink --r2 square  ->  <locus>.ld
                                      Rscript susie_rss.R  ->  <locus>_pip.tsv

``--threads`` is the number of loci in flight. susie_rss uses one core, so
each locus is pinned to one thread and the Slurm allocation stays busy.
    collect                           genome_susie_pip.tsv + pip.bed (BED5, col5 = PIP)

Locus selection mirrors the pipeline's `significant` scope: scan for genome-wide
significant SNPs, distance-clump them (lead = strongest |z|), and take a flank around
each lead. Explicit loci can be passed instead with --loci / --loci-bed.

NOT ported: the LD-block partition (`plink --blocks`) used when
locus_partition = "ld_block", and the genome-window batch mode. Loci here are always
lead +/- --locus-flank-bp, which is the pipeline's documented fallback.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import gzip
import json
import math
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

VENDOR = Path(__file__).resolve().parent / "vendor"

_ALIASES = {
    # Harmonised GWAS Catalog columns are GRCh38. They must win over the raw
    # chromosome/position columns, which are often still the author's build.
    "chr": ("hm_chrom", "chr", "chrom", "chromosome", "chr_num", "chr_num_38", "#chrom"),
    "bp": ("hm_pos", "bp", "pos", "position", "base_pair_location", "bp_38", "pos_38", "start"),
    "snp": ("hm_rsid", "snp", "rsid", "rs_id", "variant_id", "id", "markername"),
    "z": ("z", "zscore", "z_score", "z_stat"),
    "beta": ("hm_beta", "beta", "effect", "effect_size", "b"),
    "se": ("hm_se", "se", "standard_error", "stderr", "sebeta"),
    "p": ("p", "pval", "p_value", "pvalue", "p_bolt_lmm"),
    "or": ("or", "odds_ratio"),
}


@dataclass
class Lead:
    chrom: str
    bp: int
    snp: str
    abs_z: float


def open_sumstats(path: Path):
    """Text handle for plain or gzipped summary statistics."""
    if path.name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace", newline="")
    return path.open(encoding="utf-8", errors="replace", newline="")


def norm_chr(raw: str) -> str:
    """'chr7' / '7' -> '7' (reference plink files use bare numbers)."""
    s = str(raw).strip()
    return s[3:] if s.lower().startswith("chr") else s


def resolve_columns(header: list[str], overrides: dict[str, str]) -> dict[str, str]:
    norm = {h.strip().lower().replace("-", "_"): h for h in header}
    cols: dict[str, str] = {}
    for key, names in _ALIASES.items():
        if overrides.get(key):
            if overrides[key] not in header:
                raise ValueError(f"--{key}-col {overrides[key]!r} not in sumstats header")
            cols[key] = overrides[key]
            continue
        for n in names:
            if n in norm:
                cols[key] = norm[n]
                break
    for req in ("chr", "bp"):
        if req not in cols:
            raise ValueError(f"sumstats needs a {req} column (got: {header[:12]})")
    if "z" not in cols and not ("beta" in cols and "se" in cols) and not (
            "or" in cols and "se" in cols):
        raise ValueError("sumstats needs a z column, beta + se, or OR + se")
    return cols


def row_z(row: dict[str, str], cols: dict[str, str]) -> float | None:
    """z column, else beta/se, else log(OR)/SE.

    Harmonised ``hm_beta`` is already allele-aligned. A raw ``z`` column in the
    same file can refer to the author's allele, so it must not override hm_beta.
    """
    beta_name = cols.get("beta", "")
    if beta_name.lower() == "hm_beta" and "se" in cols:
        try:
            beta = float(str(row.get(beta_name, "")).strip())
            se = float(str(row.get(cols["se"], "")).strip())
        except (TypeError, ValueError):
            return None
        if se <= 0 or not math.isfinite(se) or not math.isfinite(beta):
            return None
        return beta / se
    if "z" in cols:
        try:
            z = float(str(row.get(cols["z"], "")).strip())
        except (TypeError, ValueError):
            return None
        return z if math.isfinite(z) else None
    try:
        se = float(str(row.get(cols["se"], "")).strip())
    except (TypeError, ValueError):
        return None
    if se <= 0 or not math.isfinite(se):
        return None
    if "beta" in cols:
        try:
            beta = float(str(row.get(cols["beta"], "")).strip())
        except (TypeError, ValueError):
            return None
        if not math.isfinite(beta):
            return None
        return beta / se
    try:
        odds = float(str(row.get(cols["or"], "")).strip())
    except (TypeError, ValueError):
        return None
    if odds <= 0 or not math.isfinite(odds):
        return None
    return math.log(odds) / se


def z_threshold_for_p(p: float) -> float:
    """Two-sided normal quantile; port of gwas_significance_z_threshold."""
    from statistics import NormalDist
    return abs(NormalDist().inv_cdf(p / 2.0))


def _chrom_sort_key(chrom: str) -> tuple:
    """Numeric chromosome order. String sort puts chr10 before chr2."""
    text = str(chrom)
    return (0, int(text)) if text.isdigit() else (1, text)


# One susie_rss fit has peaked near this size on the GSE244618 loci.
LOCUS_GIB = 6.0


def machine_gib_per_cpu() -> float | None:
    """Node MemTotal divided by present CPUs. None when /proc is unavailable."""
    try:
        mem_kib = None
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    mem_kib = float(line.split()[1])
                    break
        present = open("/sys/devices/system/cpu/present", encoding="utf-8").read().strip()
        n_cpu = 0
        for part in present.split(","):
            if not part:
                continue
            if "-" in part:
                start, end = part.split("-", 1)
                n_cpu += int(end) - int(start) + 1
            else:
                n_cpu += 1
        if mem_kib and n_cpu:
            return (mem_kib / 1024 / 1024) / n_cpu
    except OSError:
        return None
    return None


def locus_schedule(
    cpus: int,
    mem_gb: float | None = None,
    *,
    thread_gb: float = LOCUS_GIB,
    machine_gb_per_cpu: float | None = None,
) -> tuple[int, int]:
    """Return (loci in flight, threads per locus).

    susie_rss uses one core. The job's memory per allocated CPU stays at or
    below the node's memory per CPU. A fit heavier than that share occupies
    more than one CPU and the extras stay idle.
    """
    n_cpu = max(1, int(cpus))
    if machine_gb_per_cpu and machine_gb_per_cpu > 0 and thread_gb > machine_gb_per_cpu:
        cores_each = math.ceil(thread_gb / machine_gb_per_cpu)
    else:
        cores_each = 1
    workers = max(1, n_cpu // cores_each)
    budget = mem_gb
    if machine_gb_per_cpu and machine_gb_per_cpu > 0:
        share = n_cpu * machine_gb_per_cpu
        budget = share if budget is None else min(budget, share)
    if budget and budget > 0 and thread_gb > 0:
        workers = min(workers, max(1, int(budget // thread_gb)))
    return workers, 1


def slurm_mem_gb() -> float | None:
    """SLURM_MEM_PER_NODE is megabytes. Absent outside a Slurm job."""
    raw = os.environ.get("SLURM_MEM_PER_NODE", "").strip().lower()
    if not raw:
        return None
    try:
        if raw.endswith("g"):
            return float(raw[:-1])
        if raw.endswith("m"):
            return float(raw[:-1]) / 1024
        return float(raw) / 1024
    except ValueError:
        return None


def load_variant_index(
    sumstats: Path, cols_over: dict[str, str],
) -> tuple[dict[str, str], dict[str, list[tuple[int, str, float]]]]:
    """One pass over summary statistics: chrom -> sorted (bp, snp, z)."""
    delim = sniff(sumstats)
    index: dict[str, list[tuple[int, str, float]]] = {}
    with open_sumstats(sumstats) as fh:
        rd = csv.DictReader(fh, delimiter=delim) if delim else csv.DictReader(
            fh, delimiter=" ", skipinitialspace=True)
        cols = resolve_columns(list(rd.fieldnames or []), cols_over)
        bp_col = cols["bp"]
        chr_col = cols["chr"]
        snp_col = cols.get("snp", "")
        for row in rd:
            z = row_z(row, cols)
            if z is None:
                continue
            try:
                bp = int(float(str(row[bp_col]).strip()))
            except (TypeError, ValueError, KeyError):
                continue
            chrom = norm_chr(row.get(chr_col, ""))
            if not chrom:
                continue
            snp = str(row.get(snp_col, "") or f"{chrom}:{bp}").strip()
            index.setdefault(chrom, []).append((bp, snp, float(z)))
    for rows in index.values():
        rows.sort()
    return cols, index


def leads_from_index(
    index: dict[str, list[tuple[int, str, float]]],
    *,
    z_thresh: float,
    clump_window_bp: int,
) -> list[Lead]:
    """Distance-clump significant variants. Same rule as scan_leads."""
    leads: list[Lead] = []
    for chrom in sorted(index, key=_chrom_sort_key):
        hits = [
            Lead(chrom, bp, snp, abs(z))
            for bp, snp, z in index[chrom]
            if abs(z) >= z_thresh
        ]
        remaining = sorted(hits, key=lambda h: (-h.abs_z, h.bp))
        while remaining:
            lead = remaining.pop(0)
            leads.append(lead)
            remaining = [
                h for h in remaining if abs(h.bp - lead.bp) > clump_window_bp
            ]
    leads.sort(key=lambda h: (_chrom_sort_key(h.chrom), h.bp))
    return leads


def window_rows(
    index: dict[str, list[tuple[int, str, float]]],
    chrom: str,
    start: int,
    end: int,
) -> list[tuple[str, int, str, float]]:
    """(snp, bp, chrom, z) for variants inside [start, end]."""
    rows = index.get(str(chrom), [])
    lo = bisect.bisect_left(rows, (int(start),))
    hi = bisect.bisect_right(rows, (int(end), "\uffff", math.inf))
    return [(snp, bp, str(chrom), z) for bp, snp, z in rows[lo:hi]]


def sniff(path: Path):
    with open_sumstats(path) as fh:
        first = fh.readline()
    return "\t" if "\t" in first else (","if "," in first else None)


def scan_leads(sumstats: Path, cols_over: dict[str, str], *, z_thresh: float,
               clump_window_bp: int) -> tuple[list[Lead], dict[str, str]]:
    """Significant hits -> distance-clumped leads (port of clump_significant_leads)."""
    delim = sniff(sumstats)
    hits: list[Lead] = []
    with open_sumstats(sumstats) as fh:
        rd = csv.DictReader(fh, delimiter=delim) if delim else csv.DictReader(
            fh, delimiter=" ", skipinitialspace=True)
        cols = resolve_columns(list(rd.fieldnames or []), cols_over)
        for row in rd:
            z = row_z(row, cols)
            if z is None or abs(z) < z_thresh:
                continue
            try:
                bp = int(float(str(row[cols["bp"]]).strip()))
            except (TypeError, ValueError, KeyError):
                continue
            snp = str(row.get(cols.get("snp", ""), "") or f"{row[cols['chr']]}:{bp}").strip()
            hits.append(Lead(norm_chr(row[cols["chr"]]), bp, snp, abs(z)))

    by_chr: dict[str, list[Lead]] = {}
    for h in hits:
        by_chr.setdefault(h.chrom, []).append(h)
    leads: list[Lead] = []
    for chrom in sorted(by_chr):
        remaining = sorted(by_chr[chrom], key=lambda h: (-h.abs_z, h.bp))
        while remaining:
            lead = remaining.pop(0)
            leads.append(lead)
            remaining = [h for h in remaining if abs(h.bp - lead.bp) > clump_window_bp]
    leads.sort(key=lambda h: (_chrom_sort_key(h.chrom), h.bp))
    return leads, cols


def read_locus_rows(sumstats: Path, cols: dict[str, str], chrom: str,
                    start: int, end: int) -> list[tuple[str, int, str, float]]:
    """(snp, bp, chrom, z) for SNPs inside the locus."""
    delim = sniff(sumstats)
    out = []
    with open_sumstats(sumstats) as fh:
        rd = csv.DictReader(fh, delimiter=delim) if delim else csv.DictReader(
            fh, delimiter=" ", skipinitialspace=True)
        for row in rd:
            if norm_chr(row.get(cols["chr"], "")) != chrom:
                continue
            try:
                bp = int(float(str(row[cols["bp"]]).strip()))
            except (TypeError, ValueError, KeyError):
                continue
            if not (start <= bp <= end):
                continue
            z = row_z(row, cols)
            if z is None:
                continue
            snp = str(row.get(cols.get("snp", ""), "") or f"{chrom}:{bp}").strip()
            out.append((snp, bp, chrom, z))
    return out


def bim_snps(bim: Path) -> set[str]:
    snps = set()
    with bim.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            parts = line.split()
            if len(parts) >= 2:
                snps.add(parts[1])
    return snps


def run_locus(locus_id: str, chrom: str, rows, *, ref_prefix: Path, workdir: Path,
              n: int, L: int, threads: int) -> Path | None:
    """plink LD + susie_rss for one locus; returns its *_pip.tsv."""
    workdir.mkdir(parents=True, exist_ok=True)
    bim = Path(f"{ref_prefix}.bim")
    if not bim.is_file():
        raise FileNotFoundError(f"reference bim missing: {bim}")
    keep = bim_snps(bim)
    rows = [r for r in rows if r[0] in keep]
    # Harmonised sumstats repeat an rsid for multiallelic rows. plink drops the
    # duplicate IDs from the LD matrix, then susie_rss dies because z is longer.
    best: dict[str, tuple] = {}
    for row in rows:
        prev = best.get(row[0])
        if prev is None or abs(row[3]) > abs(prev[3]):
            best[row[0]] = row
    if len(best) < len(rows):
        print(
            f"[finemap] {locus_id}: dropped {len(rows) - len(best)} duplicate SNP ids",
            flush=True,
        )
    rows = list(best.values())
    if len(rows) < 2:
        print(
            f"[finemap] {locus_id}: {len(rows)} SNPs in the reference — skipped",
            flush=True,
        )
        return None

    extract = workdir / f"{locus_id}.snps"
    extract.write_text("\n".join(r[0] for r in rows) + "\n", encoding="utf-8")
    zscore = workdir / f"{locus_id}.zscore.tsv"
    with zscore.open("w", encoding="utf-8") as fh:
        fh.write("snp\tz\n")
        for snp, _bp, _c, z in rows:
            fh.write(f"{snp}\t{z}\n")

    ld_prefix = workdir / locus_id
    susie_prefix = workdir / locus_id
    proc = subprocess.run(
        ["bash", str(VENDOR / "run_block.sh"), str(ref_prefix), str(extract),
         str(ld_prefix), str(zscore), str(int(n)), str(susie_prefix), str(int(L)),
         str(max(1, threads)), str(VENDOR / "susie_rss.R")],
        cwd=str(workdir), capture_output=True, text=True)
    if proc.returncode != 0 or "SUSIE_OK" not in (proc.stdout or ""):
        sys.stderr.write(f"[finemap] {locus_id} failed (rc={proc.returncode}): "
                         f"{(proc.stderr or proc.stdout or '')}\n")
        return None
    pip_tsv = Path(f"{susie_prefix}_pip.tsv")
    return pip_tsv if pip_tsv.is_file() else None


def main() -> int:
    p = argparse.ArgumentParser(description="SuSiE fine-mapping -> PIP BED")
    p.add_argument("--sumstats", required=True, type=Path)
    p.add_argument("--outdir", required=True, type=Path)
    p.add_argument("--ld-reference-template", required=True,
                   help="per-chromosome plink prefix with {chr}, e.g. "
                        ".../1000G.EUR.hg38.{chr} ({chr} = 1..22, no 'chr')")
    p.add_argument("--loci", default="",
                   help="comma-separated chr:start-end; skips significance scanning")
    p.add_argument("--loci-bed", type=Path, default=None,
                   help="BED of loci; skips significance scanning")
    p.add_argument("--gwas-p-threshold", type=float, default=5e-8)
    p.add_argument("--clump-window-bp", type=int, default=250_000)
    p.add_argument("--locus-flank-bp", type=int, default=500_000)
    p.add_argument("--max-loci", type=int, default=0, help="0 = no cap")
    p.add_argument("--n", type=int, required=True, help="GWAS sample size (susie_rss n)")
    p.add_argument("--L", type=int, default=10)
    p.add_argument("--min-pip", type=float, default=0.0)
    p.add_argument("--threads", type=int, default=4,
                   help="Loci in flight. Each SuSiE fit uses one core.")
    for key in ("chr", "bp", "snp", "z", "beta", "se", "p"):
        p.add_argument(f"--{key}-col", default="")
    args = p.parse_args()

    outdir: Path = args.outdir
    outdir.mkdir(parents=True, exist_ok=True)
    cols_over = {k: getattr(args, f"{k}_col") for k in
                 ("chr", "bp", "snp", "z", "beta", "se", "p")}
    cols_over = {k: v for k, v in cols_over.items() if v}

    # --- locus selection -----------------------------------------------------
    # One pass. The old loop re-read the gzip once per locus.
    _cols, variant_index = load_variant_index(args.sumstats, cols_over)
    loci: list[tuple[str, str, int, int]] = []   # (id, chrom, start, end)
    if args.loci or args.loci_bed:
        delim_rows = []
        if args.loci:
            for raw in args.loci.split(","):
                raw = raw.strip()
                if not raw:
                    continue
                chrom, _, span = raw.partition(":")
                start, _, end = span.partition("-")
                delim_rows.append((norm_chr(chrom), int(start), int(end)))
        if args.loci_bed:
            for line in args.loci_bed.read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) >= 3 and not line.startswith(("#", "track")):
                    delim_rows.append((norm_chr(parts[0]), int(parts[1]), int(parts[2])))
        loci = [(f"locus_{c}_{s}_{e}", c, s, e) for c, s, e in delim_rows]
    else:
        z_thresh = z_threshold_for_p(float(args.gwas_p_threshold))
        leads = leads_from_index(
            variant_index, z_thresh=z_thresh,
            clump_window_bp=int(args.clump_window_bp))
        print(f"[finemap] {len(leads)} independent leads at p<{args.gwas_p_threshold} "
              f"(|z|>={z_thresh:.3f})", flush=True)
        flank = int(args.locus_flank_bp)
        loci = [(f"sig_{l.snp}".replace(":", "_"), l.chrom,
                 max(1, l.bp - flank), l.bp + flank) for l in leads]

    loci.sort(key=lambda item: (_chrom_sort_key(item[1]), item[2], item[3], item[0]))
    if args.max_loci and len(loci) > int(args.max_loci):
        loci = loci[: int(args.max_loci)]
        print(f"[finemap] capped to {len(loci)} loci (--max-loci)", flush=True)
    if not loci:
        (outdir / "finemapping_summary.json").write_text(json.dumps(
            {"status": "no_loci", "n_loci": 0}, indent=2), encoding="utf-8")
        sys.stderr.write("[finemap] no loci to fine-map — nothing written\n")
        return 0

    # --- per-locus SuSiE -----------------------------------------------------
    work = outdir / "loci"
    mem_gb = slurm_mem_gb()
    share = machine_gib_per_cpu()
    workers, per_locus_threads = locus_schedule(
        int(args.threads), mem_gb, machine_gb_per_cpu=share)
    idle = max(0, int(args.threads) - workers * per_locus_threads)
    share_note = f", node {share:.2f}G/cpu" if share else ""
    print(
        f"[finemap] {len(loci)} loci; {workers} concurrent, "
        f"{per_locus_threads} thread each, {idle} cores left idle"
        f"{share_note}",
        flush=True,
    )
    pip_rows: list[tuple[str, int, str, float]] = []   # (chrom, bp, snp, pip)
    n_ok = 0

    def _run_one(item: tuple[str, str, int, int]):
        locus_id, chrom, start, end = item
        rows = window_rows(variant_index, chrom, start, end)
        cached = work / locus_id / f"{locus_id}_pip.tsv"
        if cached.is_file() and cached.stat().st_size > 0:
            print(f"[finemap] {locus_id}: reuse existing PIP", flush=True)
            return locus_id, chrom, rows, cached
        if len(rows) < 2:
            print(
                f"[finemap] {locus_id}: {len(rows)} SNPs in sumstats — skipped",
                flush=True,
            )
            return locus_id, chrom, rows, None
        ref_prefix = Path(args.ld_reference_template.replace("{chr}", chrom))
        pip_tsv = run_locus(
            locus_id, chrom, rows, ref_prefix=ref_prefix,
            workdir=work / locus_id, n=int(args.n), L=int(args.L),
            threads=per_locus_threads,
        )
        return locus_id, chrom, rows, pip_tsv

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_run_one, item) for item in loci]
        finished = 0
        for fut in as_completed(futures):
            finished += 1
            locus_id, chrom, rows, pip_tsv = fut.result()
            print(f"[finemap] finished {finished}/{len(loci)}", flush=True)
            if pip_tsv is None:
                continue
            n_ok += 1
            bp_by_snp = {r[0]: r[1] for r in rows}
            with pip_tsv.open(encoding="utf-8") as fh:
                rd = csv.DictReader(fh, delimiter="\t")
                for row in rd:
                    snp = str(row.get("snp", "")).strip()
                    try:
                        pip = float(row.get("pip", "nan"))
                    except (TypeError, ValueError):
                        continue
                    bp = bp_by_snp.get(snp)
                    if bp is None or not math.isfinite(pip):
                        continue
                    pip_rows.append((chrom, bp, snp, pip))
            print(f"[finemap] {locus_id}: {len(rows)} SNPs -> PIPs", flush=True)

    # --- collect -------------------------------------------------------------
    pip_rows.sort(key=lambda r: (_chrom_sort_key(r[0]), r[1]))
    genome_tsv = outdir / "genome_susie_pip.tsv"
    with genome_tsv.open("w", encoding="utf-8") as fh:
        fh.write("chr\tbp\tsnp\tpip\n")
        for chrom, bp, snp, pip in pip_rows:
            fh.write(f"{chrom}\t{bp}\t{snp}\t{pip}\n")

    # BED5 for g-chromVAR importBedScore (pip_colidx = 5)
    pip_bed = outdir / "pip.bed"
    kept = 0
    with pip_bed.open("w", encoding="utf-8") as fh:
        for chrom, bp, snp, pip in pip_rows:
            if pip < float(args.min_pip):
                continue
            fh.write(f"chr{chrom}\t{bp - 1}\t{bp}\t{snp}\t{pip}\n")
            kept += 1

    (outdir / "finemapping_summary.json").write_text(json.dumps({
        "status": "ok",
        "n_loci_requested": len(loci),
        "n_loci_finemapped": n_ok,
        "locus_workers": workers,
        "threads_per_locus": per_locus_threads,
        "n_snps_with_pip": len(pip_rows),
        "n_snps_in_bed": kept,
        "min_pip": float(args.min_pip),
        "pip_bed": str(pip_bed),
        "genome_pip_tsv": str(genome_tsv),
    }, indent=2), encoding="utf-8")
    print(
        f"[finemap] {n_ok}/{len(loci)} loci fine-mapped, {kept} SNPs -> {pip_bed}",
        flush=True,
    )
    return 0 if n_ok else 1


if __name__ == "__main__":
    sys.exit(main())
