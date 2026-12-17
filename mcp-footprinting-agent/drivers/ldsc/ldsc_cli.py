#!/usr/bin/env python3
"""LDSC partitioned heritability for a footprint BED — CLI, runs inside biotools.

Three stages, so a cell-type footprint is not rebuilt once per GWAS trait and the
baseline LD scores are not copied into that footprint:

  --stage annot-l2   footprint BED -> thin one-column annot + ldsc --l2
  --stage h2         munge (unless already munged) + ldsc --h2
                     --ref-ld is the published baseline LD scores, then this footprint
  --stage all        annot-l2 followed by h2

Baseline LD scores stay in the reference bundle (baselineLD.{chr}.l2.ldscore.gz).
The footprint LD scores are one column per cell type. Only --h2 depends on the trait.
"""

from __future__ import annotations

import argparse
import fcntl
import gzip
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

AUTOSOMES = [str(i) for i in range(1, 23)]


def resolve_chroms(raw: str) -> list[str]:
    """Parse --chroms into a chromosome list. Empty / unsubstituted = all autosomes.

    Accepts "22", "20,21,22", "1-5" and a leading "chr" on any of them. Subsetting
    exists so LDSC can be smoke-tested against a single-chromosome slice of the
    reference bundle (chr22 is ~64MB against ~3.2GB for the full set) instead of
    needing the whole thing present.
    """
    raw = (raw or "").strip()
    if not raw or raw.startswith("{") or raw.lower() == "all":
        return list(AUTOSOMES)
    out: list[str] = []
    for part in raw.replace(" ", "").split(","):
        if not part:
            continue
        part = part[3:] if part.lower().startswith("chr") else part
        if "-" in part:
            lo, hi = part.split("-", 1)
            out.extend(str(c) for c in range(int(lo), int(hi) + 1))
        else:
            out.append(part)
    bad = [c for c in out if c not in AUTOSOMES]
    if bad:
        raise ValueError(f"--chroms: not autosomes 1-22: {','.join(bad)}")
    # preserve order, drop duplicates
    return list(dict.fromkeys(out))


# Cleaned names that LDSC munge_sumstats.default_cnames binds to one output field.
# A harmonized sumstats file often also keeps the raw column (effect_allele next
# to hm_effect_allele). The default map still binds that raw column, so A1/A2
# become DataFrames and `.str.upper()` fails. --ignore drops the extras.
_LDSC_FIELD_ALIASES = {
    "SNP": ("SNP", "MARKERNAME", "SNPID", "RS", "RSID", "RS_NUMBER", "RS_NUMBERS"),
    "A1": ("A1", "ALLELE1", "ALLELE_1", "EFFECT_ALLELE", "REFERENCE_ALLELE", "INC_ALLELE", "EA"),
    "A2": ("A2", "ALLELE2", "ALLELE_2", "OTHER_ALLELE", "NON_EFFECT_ALLELE", "DEC_ALLELE", "NEA"),
    "P": ("P", "PVALUE", "P_VALUE", "PVAL", "P_VAL", "GC_PVALUE"),
    "FRQ": ("EAF", "FRQ", "MAF", "FRQ_U", "F_U"),
}
_MISSING_TOKENS = {"", "NA", "na", "NaN", "nan", ".", "NULL", "null"}
# Tried, in order, when the requested frequency column is entirely missing.
_FRQ_FALLBACKS = (
    "eaf_ref", "effect_allele_frequency", "eaf", "EAF", "FRQ", "frq",
    "maf", "MAF", "a1freq", "A1FREQ",
)


def _clean_header(name: str) -> str:
    return name.upper().replace("-", "_").replace(".", "_").replace("\n", "")


def colliding_ignore_columns(columns: list[str], chosen: dict[str, str]) -> list[str]:
    """File columns LDSC would alias onto a field already set by an explicit flag."""
    chosen_names = {c for c in chosen.values() if c}
    ignore: list[str] = []
    for field, aliases in _LDSC_FIELD_ALIASES.items():
        if not chosen.get(field):
            continue
        alias_set = set(aliases)
        for col in columns:
            if col in chosen_names or col in ignore:
                continue
            if _clean_header(col) in alias_set:
                ignore.append(col)
    return ignore


def choose_frq_column(requested: str, nonempty_counts: dict[str, int]) -> str | None:
    """Keep the requested frequency column when it has values.

    An all-NA column is still loaded by munge_sumstats, and dropna(how='any')
    then removes every SNP ('No objects to concatenate').
    """
    if nonempty_counts.get(requested, 0) > 0:
        return requested
    for col, n in nonempty_counts.items():
        if col != requested and n > 0:
            return col
    return None


VENDOR = Path(__file__).resolve().parent / "vendor"


# Chromosome workers are the only parallelism. NumPy and SciPy each bundle
# an OpenBLAS that would otherwise size a thread pool from the Slurm cpuset,
# so one ldsc.py would take the whole allocation.
_CHILD_THREAD_ENV = {
    "OMP_NUM_THREADS": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "GOTO_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
}


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(_CHILD_THREAD_ENV)
    return env


# --------------------------------------------------------------------- helpers
def _write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def run(cmd: list[str], *, cwd: Path | None = None, label: str = "") -> None:
    print(f"[ldsc] {label or cmd[0]}: {' '.join(cmd[:6])}{' ...' if len(cmd) > 6 else ''}",
          flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None,
                          capture_output=True, text=True, env=_subprocess_env())
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "")
        raise RuntimeError(f"{label or cmd[0]} failed (rc={proc.returncode}):\n{tail}")


def extend_bed3(src: Path, dst: Path, extend_bp: int) -> int:
    """Port of gwas_ldsc/export_beds.py::_extend_bed3."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    n = 0
    with src.open(encoding="utf-8", errors="replace") as fin, dst.open("w", encoding="utf-8") as fout:
        for line in fin:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            try:
                start = max(0, int(parts[1]) - extend_bp)
                end = int(parts[2]) + extend_bp
            except ValueError:
                continue
            fout.write(f"{parts[0]}\t{start}\t{end}\n")
            n += 1
    return n


def ensure_patched_ldsc(cache: Path) -> Path:
    """Copy /opt/ldsc into a writable dir and apply the py3/pandas-2 patches."""
    sys.path.insert(0, str(VENDOR))
    from patch_ldsc_py3 import PATCH_VERSION, patch_tree  # vendored verbatim

    marker = cache / ".patched_ok"
    if marker.is_file() and (cache / "ldsc.py").is_file():
        if marker.read_text(encoding="utf-8").strip() == PATCH_VERSION:
            return cache
    if not (cache / "ldsc.py").is_file():
        src = Path("/opt/ldsc")
        if not (src / "ldsc.py").is_file():
            raise FileNotFoundError(
                "LDSC not found at /opt/ldsc — this stage expects the biotools image")
        cache.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src, cache, dirs_exist_ok=True)
    n = patch_tree(cache)
    marker.write_text(f"{PATCH_VERSION}\n", encoding="utf-8")
    print(f"[ldsc] patched LDSC tree at {cache} ({n} files, version {PATCH_VERSION})")
    return cache


def _resolve_munge_out_dir(args, outdir: Path) -> Path:
    """Shared trait munge dir (agent batch) or per-run ``outdir/munged``."""
    raw = getattr(args, "munged_root", None) or os.environ.get("FOOTPRINT_MCP_LDSC_MUNGED_ROOT", "")
    if raw:
        p = Path(str(raw)).expanduser().resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p
    return outdir / "munged"


def munge(args, ref_root: Path, out_dir: Path, ldsc_dir: Path) -> Path:
    """munge_sumstats unless the input already is a *.sumstats.gz."""
    src = Path(args.sumstats)
    if src.name.endswith(".sumstats.gz"):
        print(f"[ldsc] using pre-munged sumstats: {src}")
        return src

    out_dir.mkdir(parents=True, exist_ok=True)
    out_prefix = out_dir / args.trait_id
    out_gz = Path(f"{out_prefix}.sumstats.gz")
    if out_gz.is_file() and out_gz.stat().st_size > 0:
        return out_gz

    lock_path = out_dir / f"{args.trait_id}.munge.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        if out_gz.is_file() and out_gz.stat().st_size > 0:
            return out_gz

        # Drop non-autosomal rows first (port of _prep_munge_input).
        tmp_in = out_dir / f"{args.trait_id}.munge_input.tsv"
        fin_cm = (gzip.open(src, "rt", encoding="utf-8", errors="replace")
                  if src.name.endswith(".gz")
                  else src.open(encoding="utf-8", errors="replace"))
        with fin_cm as fin, tmp_in.open("w", encoding="utf-8") as fout:
            header = fin.readline()
            if not header:
                raise RuntimeError(f"empty sumstats: {src}")
            fout.write(header)
            cols = header.rstrip("\n").split("\t")
            chr_idx = next((cols.index(c) for c in
                            ("hm_chrom", "chromosome", "CHR_num", "CHR_num_38",
                             "CHR", "chr", "chrom", "Chromosome", "CHROM")
                            if c in cols), 0)
            frq_candidates: list[str] = []
            if args.frq_col in cols:
                frq_candidates.append(args.frq_col)
            for cand in _FRQ_FALLBACKS:
                if cand in cols and cand not in frq_candidates:
                    frq_candidates.append(cand)
            frq_idx = {c: cols.index(c) for c in frq_candidates}
            frq_nonempty = {c: 0 for c in frq_candidates}
            for line in fin:
                parts = line.rstrip("\n").split("\t")
                if len(parts) <= chr_idx:
                    continue
                raw = parts[chr_idx].strip()
                val = raw[3:] if raw.lower().startswith("chr") else raw
                try:
                    if int(float(val)) >= 23:
                        continue
                except ValueError:
                    if val.upper() in ("X", "Y", "MT", "M"):
                        continue
                for col, idx in frq_idx.items():
                    if idx < len(parts) and parts[idx].strip() not in _MISSING_TOKENS:
                        frq_nonempty[col] += 1
                fout.write(line)

        frq_col = choose_frq_column(args.frq_col, frq_nonempty)
        if frq_col != args.frq_col:
            if frq_col:
                print(f"[ldsc] {args.frq_col} has no values; using {frq_col} for --frq",
                      flush=True)
            else:
                print(f"[ldsc] {args.frq_col} has no values and no fallback frequency "
                      "column; skipping the MAF filter", flush=True)
        chosen = {
            "SNP": args.snp_col,
            "A1": args.a1_col,
            "A2": args.a2_col,
            "P": args.p_col,
        }
        if frq_col:
            chosen["FRQ"] = frq_col
        ignore = colliding_ignore_columns(cols, chosen)
        cmd = ["python3", str(ldsc_dir / "munge_sumstats.py"),
               "--sumstats", str(tmp_in), "--snp", args.snp_col,
               "--a1", args.a1_col, "--a2", args.a2_col, "--N", str(args.n),
               "--signed-sumstats", f"{args.beta_col},0",
               "--p", args.p_col, "--out", str(out_prefix)]
        if frq_col:
            cmd += ["--frq", frq_col]
        if ignore:
            print("[ldsc] ignoring columns that alias onto a chosen munge field: "
                  + ", ".join(ignore), flush=True)
            cmd += ["--ignore", ",".join(ignore)]
        hm3 = ref_root / args.hm3_snplist if not Path(args.hm3_snplist).is_absolute() \
            else Path(args.hm3_snplist)
        if hm3.is_file():
            cmd += ["--merge-alleles", str(hm3)]
        run(cmd, cwd=out_dir, label="munge_sumstats")
        tmp_in.unlink(missing_ok=True)
        if not out_gz.is_file():
            raise RuntimeError(f"munge_sumstats produced no {out_gz}")
        return out_gz


def retitle_gzip_header(path: Path, column: str) -> None:
    """make_anno.R writes a column named ANNOT. LDSC labels the L2 column from that header."""
    with gzip.open(path, "rt", encoding="utf-8", newline="\n") as fh:
        body = fh.read()
    nl = body.find("\n")
    if nl < 0:
        raise RuntimeError(f"empty annotation: {path}")
    text = column + body[nl:]
    if not text.endswith("\n"):
        text += "\n"
    tmp = path.with_name(path.name + ".retitle")
    with gzip.open(tmp, "wt", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def baseline_plus_footprint_ref_ld(
    baseline_dir: Path,
    baseline_prefix: str,
    annot_dir: Path,
    stem: str,
    chroms: list[str],
) -> str:
    """Comma-separated --ref-ld prefixes: every baseline chromosome, then the footprint.

    The patched LDSC reader expands a single --ref-ld-chr prefix across chromosomes,
    and skips that expansion when the value contains a comma. Listing each chromosome
    keeps baseline and the footprint as two annotation sets.
    """
    missing: list[str] = []
    parts: list[str] = []
    for chrom in chroms:
        base = baseline_dir / f"{baseline_prefix}.{chrom}"
        gz = Path(str(base) + ".l2.ldscore.gz")
        if not gz.is_file():
            missing.append(str(gz))
        parts.append(str(base))
    for chrom in chroms:
        custom = annot_dir / f"{stem}.{chrom}"
        gz = Path(str(custom) + ".l2.ldscore.gz")
        if not gz.is_file():
            missing.append(str(gz))
        parts.append(str(custom))
    if missing:
        shown = "\n  ".join(missing[:8])
        extra = "" if len(missing) <= 8 else f"\n  ... {len(missing) - 8} more"
        raise FileNotFoundError(f"LD score files missing:\n  {shown}{extra}")
    return ",".join(parts)


def footprint_l2(chrom: str, *, stem: str, bed3: Path, annot_dir: Path,
                 plink_dir: Path, plink_prefix: str, ldsc_dir: Path) -> None:
    """One chromosome of the footprint column. Baseline is not copied in."""
    thin = annot_dir / f"{stem}.{chrom}.annot.gz"
    bim = plink_dir / f"{plink_prefix}.{chrom}.bim"
    if not thin.is_file() or thin.stat().st_size == 0:
        run(["Rscript", str(VENDOR / "make_anno.R"), str(bed3), str(bim),
             str(thin), "thin-annot"], cwd=annot_dir, label=f"make_anno chr{chrom}")
    with gzip.open(thin, "rt", encoding="utf-8", newline="\n") as fh:
        header = fh.readline().rstrip("\n")
    if header != stem:
        retitle_gzip_header(thin, stem)

    prefix = annot_dir / f"{stem}.{chrom}"
    ldscore = Path(f"{prefix}.l2.ldscore.gz")
    if ldscore.is_file() and ldscore.stat().st_size > 0 \
            and Path(f"{prefix}.l2.M").is_file() and Path(f"{prefix}.l2.M_5_50").is_file():
        return
    for suffix in (".l2.M", ".l2.M_5_50", ".l2.ldscore"):
        Path(f"{prefix}{suffix}").unlink(missing_ok=True)
    run(["python3", str(ldsc_dir / "ldsc.py"), "--l2",
         "--bfile", str(plink_dir / f"{plink_prefix}.{chrom}"),
         "--ld-wind-cm", "1", "--annot", str(thin), "--thin-annot",
         "--out", str(prefix), "--yes-really"],
        cwd=annot_dir, label=f"ldsc --l2 chr{chrom}")


def _read_n_regions(annot_dir: Path) -> int:
    for path in (annot_dir.parent / "ldsc_status.json", annot_dir / "ldsc_status.json"):
        if not path.is_file():
            continue
        try:
            return int(json.loads(path.read_text(encoding="utf-8")).get("n_bed_regions") or 0)
        except (OSError, json.JSONDecodeError, TypeError, ValueError):
            return 0
    return 0


def run_partitioned_h2(
    args,
    *,
    stem: str,
    annot_dir: Path,
    n_regions: int,
    munged: Path,
    ldsc_dir: Path,
    baseline_dir: Path,
    w_ld_prefix: Path,
    frq_prefix: Path,
    chroms: list[str],
    outdir: Path,
) -> int:
    """Regress one trait. Baseline and the footprint stay separate LD-score sets."""
    if chroms != AUTOSOMES and len(chroms) != 1:
        sys.stderr.write(
            f"[ldsc] --chroms {','.join(chroms)}: LDSC can partition either one "
            "chromosome or all 22, not an arbitrary subset. Use a single "
            "chromosome for a smoke test, or all of 1-22 for a real run.\n")
        return 1
    try:
        ref_ld = baseline_plus_footprint_ref_ld(
            baseline_dir, args.baseline_prefix, annot_dir, stem, chroms)
    except FileNotFoundError as exc:
        sys.stderr.write(f"[ldsc] {exc}\n")
        return 1
    if len(chroms) == 1:
        c = chroms[0]
        ld_args = ["--ref-ld", ref_ld,
                   "--w-ld", f"{w_ld_prefix}{c}",
                   "--frqfile", f"{frq_prefix}{c}"]
        print(f"[ldsc] single-chromosome mode: baseline + footprint on chr{c}",
              file=sys.stderr, flush=True)
    else:
        ld_args = ["--ref-ld", ref_ld,
                   "--w-ld-chr", str(w_ld_prefix),
                   "--frqfile-chr", str(frq_prefix)]
    results_dir = outdir / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    out_prefix = results_dir / f"{args.trait_id}_baseline_plus_{stem}_ldsc"
    cmd = ["python3", str(ldsc_dir / "ldsc.py"), "--h2", str(munged),
           *ld_args,
           "--overlap-annot", "--print-coefficients", "--print-cov",
           "--print-delete-vals", "--out", str(out_prefix)]
    # Do not pass --invert-anyway. LDSC errors when the LD-score condition
    # number exceeds 100000; that annotation is not an enrichment.
    run(cmd, cwd=results_dir, label="ldsc --h2")
    results = Path(f"{out_prefix}.results")
    if not results.is_file():
        sys.stderr.write(f"[ldsc] no results file at {results}\n")
        return 1
    last = [line for line in results.read_text(encoding="utf-8").splitlines() if line.strip()][-1]
    _write_json_atomic(outdir / "ldsc_summary.json", {
        "status": "ok",
        "trait_id": args.trait_id,
        "annotation_stem": stem,
        "annotation_layout": "baseline_ldscore_plus_thin_footprint",
        "n_bed_regions": n_regions,
        "annot_dir": str(annot_dir),
        "results": str(results),
        "last_row": last,
    })
    _write_json_atomic(outdir / "ldsc_status.json", {
        "stage": "complete",
        "trait_id": args.trait_id,
        "annotation_stem": stem,
        "results": str(results),
    })
    print(f"[ldsc] results -> {results}")
    print(f"[ldsc] {last}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="LDSC partitioned heritability for footprints")
    p.add_argument("--footprint-bed", type=Path, required=False,
                   help="footprint BED (not required with --munge-only)")
    p.add_argument("--sumstats", type=Path,
                   help="raw GWAS sumstats TSV, or an already-munged *.sumstats.gz. "
                        "Not used by --stage annot-l2.")
    p.add_argument("--outdir", required=True, type=Path)
    p.add_argument("--stage", choices=("all", "annot-l2", "h2"), default="all",
                   help="annot-l2 writes the footprint LD scores; h2 regresses one trait "
                        "against the published baseline LD scores plus those footprint scores")
    p.add_argument("--annot-dir", type=Path, default=None,
                   help="footprint LD-score directory for --stage h2 (default: <outdir>/annot)")
    p.add_argument("--trait-id", default="trait")
    p.add_argument("--munge-only", action="store_true",
                   help="only munge sumstats to <munged-root or outdir>/<trait-id>.sumstats.gz")
    p.add_argument(
        "--munged-root",
        type=Path,
        default=None,
        help="shared munged sumstats dir (trait-id.sumstats.gz); also FOOTPRINT_MCP_LDSC_MUNGED_ROOT",
    )
    # reference layout (defaults mirror config.global.toml [tools.gwas_ldsc])
    p.add_argument("--ldsc-ref-root", required=True, type=Path)
    p.add_argument("--plink-dir", default="plink_files_GRCh38")
    p.add_argument("--plink-prefix", default="1000G.EUR.hg38")
    p.add_argument("--baseline-dir", default="baselineLD_v2.2_GRCh38")
    p.add_argument("--baseline-prefix", default="baselineLD")
    p.add_argument("--w-ld-prefix", default="weights_GRCh38/weights.hm3_noMHC.")
    p.add_argument("--frq-prefix", default="frq_GRCh38/1000G.mac5eur.")
    p.add_argument("--hm3-snplist", default="w_hm3.snplist")
    # munge column names
    p.add_argument("--snp-col", default="SNP")
    p.add_argument("--a1-col", default="A1")
    p.add_argument("--a2-col", default="A2")
    p.add_argument("--frq-col", default="FRQ")
    p.add_argument("--beta-col", default="BETA")
    p.add_argument("--p-col", default="P")
    p.add_argument("--n", type=int, default=0, help="GWAS sample size (munge --N)")
    # behaviour
    p.add_argument("--extend-bp", type=int, default=0)
    p.add_argument("--min-bed-regions", type=int, default=100)
    _default_threads = 4
    try:
        _default_threads = max(1, int(os.environ.get("SLURM_CPUS_PER_TASK", "4")))
    except ValueError:
        pass
    p.add_argument("--threads", type=int, default=_default_threads)
    p.add_argument("--chroms", default="",
                   help="autosome subset for smoke tests, e.g. '22' or '20-22'. "
                        "Default: all of 1-22. A subset makes the h2 estimate "
                        "partial-genome and NOT comparable to a full run.")
    args = p.parse_args()

    outdir: Path = args.outdir
    outdir.mkdir(parents=True, exist_ok=True)
    ref_root: Path = args.ldsc_ref_root

    def under_ref(v: str) -> Path:
        return Path(v) if Path(v).is_absolute() else ref_root / v

    plink_dir = under_ref(args.plink_dir)
    baseline_dir = under_ref(args.baseline_dir)
    w_ld_prefix = under_ref(args.w_ld_prefix)
    frq_prefix = under_ref(args.frq_prefix)

    if not ref_root.is_dir():
        sys.stderr.write(f"[ldsc] ldsc_ref_root not found: {ref_root}\n")
        return 1

    ldsc_dir = ensure_patched_ldsc(outdir / ".ldsc_py3")

    if args.munge_only:
        if args.sumstats is None:
            sys.stderr.write("[ldsc] --sumstats is required for --munge-only\n")
            return 2
        munged = munge(args, ref_root, _resolve_munge_out_dir(args, outdir), ldsc_dir)
        _write_json_atomic(outdir / "ldsc_summary.json", {
            "status": "munge_only",
            "trait_id": args.trait_id,
            "munged_sumstats": str(munged),
        })
        print(f"[ldsc] munge-only complete -> {munged}")
        return 0

    if args.stage in ("h2", "all") and args.sumstats is None:
        sys.stderr.write("[ldsc] --sumstats is required for --stage h2\n")
        return 2
    if args.footprint_bed is None:
        sys.stderr.write("[ldsc] --footprint-bed is required unless --munge-only\n")
        return 2

    stem = f"{args.footprint_bed.stem}.fps{int(args.extend_bp)}.hg38"
    chroms = resolve_chroms(args.chroms)
    if chroms != AUTOSOMES:
        print(f"[ldsc] CHROMOSOME SUBSET: {','.join(chroms)} — partial-genome "
              f"heritability, for smoke-testing only. Do not report these numbers.",
              file=sys.stderr, flush=True)

    if args.stage == "h2":
        annot_dir = args.annot_dir or (outdir / "annot")
        munged = munge(args, ref_root, _resolve_munge_out_dir(args, outdir), ldsc_dir)
        print(f"[ldsc] munged sumstats: {munged}")
        return run_partitioned_h2(
            args, stem=stem, annot_dir=annot_dir, n_regions=_read_n_regions(annot_dir),
            munged=munged, ldsc_dir=ldsc_dir, baseline_dir=baseline_dir,
            w_ld_prefix=w_ld_prefix, frq_prefix=frq_prefix, chroms=chroms, outdir=outdir)

    # Footprint LD scores do not depend on the GWAS trait.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "_vendor_pipeline"))
    from pipelines.footprint_motif.prep_footprints import build_footprints_3

    raw = outdir / f"{stem}.bed3.raw"
    bed3 = outdir / f"{stem}.bed3"
    build_footprints_3(args.footprint_bed, raw)
    n_regions = extend_bed3(raw, bed3, int(args.extend_bp))
    raw.unlink(missing_ok=True)
    print(f"[ldsc] {n_regions} annotation regions -> {bed3}")
    if n_regions < int(args.min_bed_regions):
        _write_json_atomic(outdir / "ldsc_summary.json", {
            "status": "skipped_sparse_annotation",
            "n_bed_regions": n_regions,
            "min_bed_regions": int(args.min_bed_regions),
        })
        sys.stderr.write(
            f"[ldsc] only {n_regions} regions (< {args.min_bed_regions}) — "
            "LDSC would be unreliable; skipping\n")
        return 0

    annot_dir = outdir / "annot"
    annot_dir.mkdir(parents=True, exist_ok=True)
    errors: list[str] = []
    print(
        f"[ldsc] footprint LD scores, {len(chroms)} chromosomes, "
        f"{int(args.threads)} at a time; BLAS/OpenMP pinned to 1 thread",
        flush=True,
    )
    with ThreadPoolExecutor(max_workers=max(1, int(args.threads))) as pool:
        futs = {pool.submit(footprint_l2, c, stem=stem, bed3=bed3, annot_dir=annot_dir,
                            plink_dir=plink_dir, plink_prefix=args.plink_prefix,
                            ldsc_dir=ldsc_dir): c for c in chroms}
        for fut in as_completed(futs):
            try:
                fut.result()
            except Exception as exc:
                errors.append(f"chr{futs[fut]}: {exc}")
    if errors:
        sys.stderr.write("[ldsc] per-chromosome failures:\n  " + "\n  ".join(errors) + "\n")
        return 1

    _write_json_atomic(outdir / "ldsc_status.json", {
        "stage": "annot_l2_complete",
        "annotation_layout": "thin_footprint",
        "annotation_stem": stem,
        "n_bed_regions": n_regions,
        "annot_dir": str(annot_dir),
    })
    if args.stage == "annot-l2":
        print(f"[ldsc] footprint LD scores -> {annot_dir}")
        return 0

    munged = munge(args, ref_root, _resolve_munge_out_dir(args, outdir), ldsc_dir)
    print(f"[ldsc] munged sumstats: {munged}")
    return run_partitioned_h2(
        args, stem=stem, annot_dir=annot_dir, n_regions=n_regions,
        munged=munged, ldsc_dir=ldsc_dir, baseline_dir=baseline_dir,
        w_ld_prefix=w_ld_prefix, frq_prefix=frq_prefix, chroms=chroms, outdir=outdir)


if __name__ == "__main__":
    sys.exit(main())
