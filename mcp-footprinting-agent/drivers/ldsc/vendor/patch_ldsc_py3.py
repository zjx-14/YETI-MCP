"""Python 3 / pandas 2.x compatibility patches for abdenlab/ldsc."""

from __future__ import annotations

import re
from pathlib import Path

PATCH_VERSION = "14"

SUMSTATS_API_SHIM_MARKER = "# gwas_ldsc pipeline API compat"
CHR_LD_READ_PATCH_MARKER = "# gwas_ldsc chr-split ld read patch"
PARSE_CHR_FH_FIX_MARKER = "# gwas_ldsc parse ldscore/annot chr fh fix"
OVERLAP_OUTPUT_PATCH_MARKER = "# gwas_ldsc hsq overlap_output rename patch"
COND_LINALG_PATCH_MARKER = "# gwas_ldsc check_ld_condition_number linalg patch"
JACKKNIFE_LINALG_PATCH_MARKER = "# gwas_ldsc jackknife delete solve linalg patch"
ENRICHMENT_DIV_PATCH_MARKER = "# gwas_ldsc enrichment safe divide patch"
OVERLAP_OUTPUT_DIV_PATCH_MARKER = "# gwas_ldsc overlap_output safe divide patch"
NUMPY_ERR_PATCH_MARKER = "# gwas_ldsc numpy errstate patch"
COND_OVERFLOW_PATCH_MARKER = "# gwas_ldsc check_ld cond overflow patch"
OVERLAP_ALIGN_PATCH_MARKER = "# gwas_ldsc overlap_output align broadcast patch"
OVERLAP_HSQ_DIV_PATCH_MARKER = "# gwas_ldsc overlap_output hsq divide patch"


def apply_py3_patches(text: str) -> str:
    text = text.replace(
        'open(args.out + "." + file_suffix + ".M", "wb")',
        'open(args.out + "." + file_suffix + ".M", "w")',
    )
    text = text.replace(
        'open(args.out + "." + file_suffix + ".M_5_50", "wb")',
        'open(args.out + "." + file_suffix + ".M_5_50", "w")',
    )
    text = text.replace("traceback.format_exc(ex)", "traceback.format_exc()")
    text = text.replace(".iteritems()", ".items()")
    text = text.replace(".iterkeys()", ".keys()")
    text = text.replace(".itervalues()", ".values()")
    return _fix_pandas_ix(text)


def _fix_pandas_ix(text: str) -> str:
    # Positional row/column slices: .ix[:, cols] or .ix[1:, :]
    text = text.replace(".ix[:,", ".iloc[:,")
    text = re.sub(r"\.ix\[(\d+):", r".iloc[\1:", text)

    def row_col(m: re.Match[str]) -> str:
        expr = m.group(1).strip()
        if expr.startswith(":") or re.fullmatch(r"\d+:\s*", expr):
            return f".iloc[{expr}, :]"
        return f".loc[{expr}, :]"

    return re.sub(r"\.ix\[([^]]+),\s*:\]", row_col, text)


def patch_parse_chr_fh_fixes(parse_py: Path) -> bool:
    """ldscore() uses fh; annot() must use fh_list[0] before its enumerate loop."""
    path = Path(parse_py)
    text = path.read_text(encoding="utf-8")
    if PARSE_CHR_FH_FIX_MARKER in text:
        return False
    changed = False
    wrong_ld = (
        "        chrs = get_present_chrs(fh_list[0], num + 1)\n"
        "        first_fh = sub_chr(fh, chrs[0]) + suffix"
    )
    right_ld = (
        "        chrs = get_present_chrs(fh, num + 1)\n"
        "        first_fh = sub_chr(fh, chrs[0]) + suffix"
    )
    if wrong_ld in text:
        text = text.replace(wrong_ld, right_ld, 1)
        changed = True
    wrong_annot = (
        "    if num is not None:  # 22 files, one for each chromosome\n"
        "        chrs = get_present_chrs(fh, num + 1)\n"
        "        for i, fh in enumerate(fh_list):"
    )
    right_annot = (
        "    if num is not None:  # 22 files, one for each chromosome\n"
        "        chrs = get_present_chrs(fh_list[0], num + 1)\n"
        "        for i, fh in enumerate(fh_list):"
    )
    if wrong_annot in text:
        text = text.replace(wrong_annot, right_annot, 1)
        changed = True
    if not changed:
        raise RuntimeError(f"patch_parse_chr_fh_fixes: expected snippets missing in {path}")
    path.write_text(text.rstrip() + f"\n{PARSE_CHR_FH_FIX_MARKER}\n", encoding="utf-8")
    return True


def patch_sumstats_chr_ld_reads(sumstats_py: Path) -> bool:
    """Pass num=NUM_CHROMOSOMES for *-chr prefixes (fork no longer expands [1-22])."""
    path = Path(sumstats_py)
    text = path.read_text(encoding="utf-8")
    if CHR_LD_READ_PATCH_MARKER in text:
        return False
    replacements = [
        (
            "            ref_ld = ps.ldscore_fromlist(split_paths(args.ref_ld_chr))",
            "            _n_chr = None if \",\" in args.ref_ld_chr else NUM_CHROMOSOMES\n"
            "            ref_ld = ps.ldscore_fromlist(split_paths(args.ref_ld_chr), num=_n_chr)",
        ),
        (
            "            annot_matrix, m_tot = ps.annot(split_paths(args.ref_ld_chr), frqfile=args.frqfile_chr)",
            "            _n_chr = None if \",\" in args.ref_ld_chr else NUM_CHROMOSOMES\n"
            "            annot_matrix, m_tot = ps.annot("
            "split_paths(args.ref_ld_chr), num=_n_chr, frqfile=args.frqfile_chr)",
        ),
        (
            "            m_annot_list = ps.M_fromlist(split_paths(args.ref_ld_chr), common=(not args.not_M_5_50))",
            "            _n_chr = None if \",\" in args.ref_ld_chr else NUM_CHROMOSOMES\n"
            "            m_annot_list = ps.M_fromlist("
            "split_paths(args.ref_ld_chr), num=_n_chr, common=(not args.not_M_5_50))",
        ),
        (
            "            w_ld = ps.ldscore_fromlist(split_paths(args.w_ld_chr))",
            "            _n_wchr = None if \",\" in args.w_ld_chr else NUM_CHROMOSOMES\n"
            "            w_ld = ps.ldscore_fromlist(split_paths(args.w_ld_chr), num=_n_wchr)",
        ),
    ]
    for old, new in replacements:
        if old not in text:
            raise RuntimeError(f"patch_sumstats_chr_ld_reads: expected snippet missing in {path}")
        text = text.replace(old, new, 1)
    path.write_text(text.rstrip() + f"\n{CHR_LD_READ_PATCH_MARKER}\n", encoding="utf-8")
    return True


def patch_sumstats_overlap_output(sumstats_py: Path) -> bool:
    """Forked regressions.Hsq exposes _overlap_output, not overlap_output."""
    path = Path(sumstats_py)
    text = path.read_text(encoding="utf-8")
    if OVERLAP_OUTPUT_PATCH_MARKER in text:
        return False
    old = "hsqhat.overlap_output("
    new = "hsqhat._overlap_output("
    if old not in text:
        raise RuntimeError(f"patch_sumstats_overlap_output: expected call missing in {path}")
    text = text.replace(old, new)
    path.write_text(text.rstrip() + f"\n{OVERLAP_OUTPUT_PATCH_MARKER}\n", encoding="utf-8")
    return True


def patch_check_ld_condition_number_linalg(sumstats_py: Path) -> bool:
    """np.linalg.cond may raise LinAlgError; treat as ill-conditioned."""
    path = Path(sumstats_py)
    text = path.read_text(encoding="utf-8")
    if COND_LINALG_PATCH_MARKER in text:
        return False
    old = "        condition_number = int(np.linalg.cond(ref_ld))"
    new = (
        "        try:\n"
        "            condition_number = int(np.linalg.cond(ref_ld))\n"
        "        except np.linalg.LinAlgError:\n"
        "            condition_number = 10**9"
    )
    if old not in text:
        raise RuntimeError(
            f"patch_check_ld_condition_number_linalg: expected snippet missing in {path}"
        )
    text = text.replace(old, new, 1)
    path.write_text(text.rstrip() + f"\n{COND_LINALG_PATCH_MARKER}\n", encoding="utf-8")
    return True


def patch_sumstats_api_compat(sumstats_py: Path) -> bool:
    """Alias ldsc.py entrypoint names to forked sumstats function names."""
    path = Path(sumstats_py)
    text = path.read_text(encoding="utf-8")
    if SUMSTATS_API_SHIM_MARKER in text:
        return False
    shim = f"""
{SUMSTATS_API_SHIM_MARKER}
estimate_h2 = estimate_heritability
estimate_rg = estimate_genetic_correlation
cell_type_specific = estimate_cell_type_specific_heritability
"""
    path.write_text(text.rstrip() + "\n" + shim, encoding="utf-8")
    return True


def patch_jackknife_delete_solve_linalg(jackknife_py: Path) -> bool:
    """Leave-one-block jackknife may hit singular delete_xtx; use lstsq fallback."""
    path = Path(jackknife_py)
    text = path.read_text(encoding="utf-8")
    if JACKKNIFE_LINALG_PATCH_MARKER in text:
        return False
    old = "            delete_values[j, ...] = np.linalg.solve(delete_xtx, delete_xty).reshape((1, p))"
    new = (
        "            try:\n"
        "                coef = np.linalg.solve(delete_xtx, delete_xty)\n"
        "            except np.linalg.LinAlgError:\n"
        "                coef = np.linalg.lstsq(delete_xtx, delete_xty, rcond=None)[0]\n"
        "            delete_values[j, ...] = coef.reshape((1, p))"
    )
    if old not in text:
        raise RuntimeError(
            f"patch_jackknife_delete_solve_linalg: expected snippet missing in {path}"
        )
    text = text.replace(old, new, 1)
    path.write_text(text.rstrip() + f"\n{JACKKNIFE_LINALG_PATCH_MARKER}\n", encoding="utf-8")
    return True


def patch_regressions_enrichment_divide(regressions_py: Path) -> bool:
    """Sparse custom annotations can have M=0; avoid divide-by-zero in enrichment."""
    path = Path(regressions_py)
    text = path.read_text(encoding="utf-8")
    if ENRICHMENT_DIV_PATCH_MARKER in text:
        return False
    old = "        enrichment = np.divide(cat, M) / (tot / M_tot)"
    new = (
        "        with np.errstate(divide='ignore', invalid='ignore'):\n"
        "            enrichment = np.divide(cat, M) / (tot / M_tot)\n"
        "        enrichment = np.nan_to_num(enrichment, nan=0.0, posinf=0.0, neginf=0.0)"
    )
    if old not in text:
        raise RuntimeError(
            f"patch_regressions_enrichment_divide: expected snippet missing in {path}"
        )
    text = text.replace(old, new, 1)
    path.write_text(text.rstrip() + f"\n{ENRICHMENT_DIV_PATCH_MARKER}\n", encoding="utf-8")
    return True


def patch_regressions_overlap_output_divide(regressions_py: Path) -> bool:
    """Sparse overlap categories can have M_annot=0."""
    path = Path(regressions_py)
    text = path.read_text(encoding="utf-8")
    if OVERLAP_OUTPUT_DIV_PATCH_MARKER in text:
        return False
    old = "            overlap_matrix_prop[i, :] = overlap_matrix[i, :] / M_annot"
    new = (
        "            with np.errstate(divide='ignore', invalid='ignore'):\n"
        "                prop_row = overlap_matrix[i, :] / M_annot\n"
        "            overlap_matrix_prop[i, :] = np.nan_to_num("
        "prop_row, nan=0.0, posinf=0.0, neginf=0.0)"
    )
    if old not in text:
        raise RuntimeError(
            "patch_regressions_overlap_output_divide: expected snippet missing in "
            f"{path}"
        )
    text = text.replace(old, new, 1)
    path.write_text(text.rstrip() + f"\n{OVERLAP_OUTPUT_DIV_PATCH_MARKER}\n", encoding="utf-8")
    return True


def patch_ldsc_numpy_errstate(ldsc_py: Path) -> bool:
    """Sparse custom annotations trigger divide-by-zero throughout LDSC."""
    path = Path(ldsc_py)
    text = path.read_text(encoding="utf-8")
    if NUMPY_ERR_PATCH_MARKER in text:
        return False
    needle = "import numpy as np\n"
    insert = (
        "import numpy as np\n"
        "np.seterr(divide='ignore', invalid='ignore')  "
        f"{NUMPY_ERR_PATCH_MARKER}\n"
    )
    if needle not in text:
        raise RuntimeError(f"patch_ldsc_numpy_errstate: import missing in {path}")
    text = text.replace(needle, insert, 1)
    path.write_text(text, encoding="utf-8")
    return True


def patch_regressions_overlap_align(regressions_py: Path) -> bool:
    """Align overlap_matrix row width to M_annot (sparse custom annots)."""
    path = Path(regressions_py)
    text = path.read_text(encoding="utf-8")
    if OVERLAP_ALIGN_PATCH_MARKER in text:
        return False
    old_blocks = (
        """        overlap_matrix_prop = np.zeros([self.n_annot, self.n_annot])
        for i in range(self.n_annot):
            with np.errstate(divide='ignore', invalid='ignore'):
                prop_row = overlap_matrix[i, :] / M_annot
            overlap_matrix_prop[i, :] = np.nan_to_num(prop_row, nan=0.0, posinf=0.0, neginf=0.0)""",
        """        overlap_matrix_prop = np.zeros([self.n_annot, self.n_annot])
        for i in range(self.n_annot):
            overlap_matrix_prop[i, :] = overlap_matrix[i, :] / M_annot""",
    )
    new = (
        "        overlap_matrix_prop = np.zeros([self.n_annot, self.n_annot])\n"
        "        m_vec = np.asarray(M_annot).reshape(-1)\n"
        "        for i in range(self.n_annot):\n"
        "            row = np.asarray(overlap_matrix[i, :]).reshape(-1)\n"
        "            n = min(row.shape[0], m_vec.shape[0])\n"
        "            with np.errstate(divide='ignore', invalid='ignore'):\n"
        "                prop_row = row[:n] / m_vec[:n]\n"
        "            overlap_matrix_prop[i, :n] = np.nan_to_num(\n"
        "                prop_row, nan=0.0, posinf=0.0, neginf=0.0\n"
        f"            )  {OVERLAP_ALIGN_PATCH_MARKER}"
    )
    for old in old_blocks:
        if old in text:
            text = text.replace(old, new, 1)
            path.write_text(text, encoding="utf-8")
            return True
    return False


def patch_regressions_overlap_hsq_divide(regressions_py: Path) -> bool:
    path = Path(regressions_py)
    text = path.read_text(encoding="utf-8")
    if OVERLAP_HSQ_DIV_PATCH_MARKER in text:
        return False
    old = (
        "        prop_M_overlap = M_annot / M_tot\n"
        "        enrichment = prop_hsq_overlap / prop_M_overlap\n"
        "        enrichment_se = prop_hsq_overlap_se / prop_M_overlap"
    )
    new = (
        "        with np.errstate(divide='ignore', invalid='ignore'):\n"
        "            prop_M_overlap = np.divide(M_annot, M_tot)\n"
        "            enrichment = np.divide(prop_hsq_overlap, prop_M_overlap)\n"
        "            enrichment_se = np.divide(prop_hsq_overlap_se, prop_M_overlap)\n"
        "        enrichment = np.nan_to_num(enrichment, nan=0.0, posinf=0.0, neginf=0.0)\n"
        "        enrichment_se = np.nan_to_num(enrichment_se, nan=0.0, posinf=0.0, neginf=0.0)\n"
        f"        prop_M_overlap = np.nan_to_num(prop_M_overlap, nan=0.0, posinf=0.0, neginf=0.0)  "
        f"{OVERLAP_HSQ_DIV_PATCH_MARKER}"
    )
    if old not in text:
        return False
    text = text.replace(old, new, 1)
    path.write_text(text, encoding="utf-8")
    return True


def patch_check_ld_condition_number_overflow(sumstats_py: Path) -> bool:
    """np.linalg.cond may be inf; int(inf) raises OverflowError."""
    path = Path(sumstats_py)
    text = path.read_text(encoding="utf-8")
    if COND_OVERFLOW_PATCH_MARKER in text:
        return False
    old = "        except np.linalg.LinAlgError:\n            condition_number = 10**9"
    new = (
        "        except (np.linalg.LinAlgError, OverflowError, ValueError):\n"
        "            condition_number = 10**9  "
        f"{COND_OVERFLOW_PATCH_MARKER}"
    )
    if old not in text:
        return False
    text = text.replace(old, new, 1)
    path.write_text(text, encoding="utf-8")
    return True


def patch_relax_numpy_errmode(cache_dir: Path) -> int:
    """regressions/jackknife reset errmode to raise; relax for sparse Wellington beds."""
    old = 'np.seterr(divide="raise", invalid="raise")'
    new = 'np.seterr(divide="ignore", invalid="ignore")  # gwas_ldsc sparse annot'
    n = 0
    for py in sorted(cache_dir.rglob("*.py")):
        text = py.read_text(encoding="utf-8")
        if old not in text:
            continue
        py.write_text(text.replace(old, new), encoding="utf-8")
        n += 1
    return n


def patch_tree(cache_dir: Path) -> int:
    n = 0
    for py in sorted(cache_dir.rglob("*.py")):
        raw = py.read_text(encoding="utf-8")
        patched = apply_py3_patches(raw)
        if patched != raw:
            py.write_text(patched, encoding="utf-8")
            n += 1
    sumstats = cache_dir / "ldscore" / "sumstats.py"
    if sumstats.is_file():
        if patch_sumstats_api_compat(sumstats):
            n += 1
        if patch_sumstats_chr_ld_reads(sumstats):
            n += 1
        if patch_sumstats_overlap_output(sumstats):
            n += 1
        if patch_check_ld_condition_number_linalg(sumstats):
            n += 1
        if patch_check_ld_condition_number_overflow(sumstats):
            n += 1
    parse_py = cache_dir / "ldscore" / "parse.py"
    if parse_py.is_file() and patch_parse_chr_fh_fixes(parse_py):
        n += 1
    jackknife_py = cache_dir / "ldscore" / "jackknife.py"
    if jackknife_py.is_file() and patch_jackknife_delete_solve_linalg(jackknife_py):
        n += 1
    regressions_py = cache_dir / "ldscore" / "regressions.py"
    if regressions_py.is_file() and patch_regressions_enrichment_divide(regressions_py):
        n += 1
    if regressions_py.is_file() and patch_regressions_overlap_output_divide(regressions_py):
        n += 1
    if regressions_py.is_file() and patch_regressions_overlap_align(regressions_py):
        n += 1
    if regressions_py.is_file() and patch_regressions_overlap_hsq_divide(regressions_py):
        n += 1
    ldsc_py = cache_dir / "ldsc.py"
    if ldsc_py.is_file() and patch_ldsc_numpy_errstate(ldsc_py):
        n += 1
    n += patch_relax_numpy_errmode(cache_dir)
    return n


def patch_ldsc_py3_file(ldsc_py: Path) -> bool:
    path = Path(ldsc_py)
    text = path.read_text(encoding="utf-8")
    patched = apply_py3_patches(text)
    if patched == text:
        return False
    path.write_text(patched, encoding="utf-8")
    return True
