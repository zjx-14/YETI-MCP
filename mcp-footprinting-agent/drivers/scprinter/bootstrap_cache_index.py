#!/usr/bin/env python3
"""Build indexed FASTA/GFF sidecars for offline scPrinter benchmark (run inside scprinter SIF).

Creates under SCPRINTER_DATA:
  gencode_v41_GRCh38.fa.gz.decomp (+ .fai)
  gencode_v41_GRCh38.gff3.gz.decomp (+ .decomp.db)
  gencode_v41_GRCh38.gff3.gz.db -> ...decomp.db

Required when ``use_scprinter_cache_only`` is true on compute nodes (no rebuild on unit runs).
"""
from __future__ import annotations

import gzip
import os
import shutil
import sys
from pathlib import Path


def _decompress_gz(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + f".tmp.{os.getpid()}")
    with gzip.open(src, "rb") as inf, tmp.open("wb") as outf:
        shutil.copyfileobj(inf, outf)
    tmp.rename(dest)


def main() -> int:
    cache = Path(os.environ.get("SCPRINTER_DATA", "")).expanduser().resolve()
    if not cache.is_dir():
        print(f"[bootstrap-index] SCPRINTER_DATA is not a directory: {cache}", file=sys.stderr)
        return 2

    fa_gz = cache / "gencode_v41_GRCh38.fa.gz"
    if not fa_gz.is_file():
        print(f"[bootstrap-index] missing {fa_gz}", file=sys.stderr)
        return 3

    fa_decomp = Path(f"{fa_gz}.decomp")
    fa_fai = Path(f"{fa_decomp}.fai")
    if not (fa_decomp.is_file() and fa_decomp.stat().st_size > 0 and fa_fai.is_file()):
        print(f"[bootstrap-index] FASTA decomp/index -> {fa_decomp}")
        _decompress_gz(fa_gz, fa_decomp)
        from pyfaidx import Fasta

        Fasta(str(fa_decomp), build_index=True, as_raw=True)
    else:
        print(f"[bootstrap-index] reuse FASTA index {fa_decomp}")

    gff_gz = cache / "gencode_v41_GRCh38.gff3.gz"
    if not gff_gz.is_file():
        print(f"[bootstrap-index] missing {gff_gz}", file=sys.stderr)
        return 4

    gff_decomp = Path(f"{gff_gz}.decomp")
    gff_db = Path(f"{gff_decomp}.db")
    gff_db_alias = Path(f"{gff_gz}.db")

    if not (gff_decomp.is_file() and gff_decomp.stat().st_size > 0):
        print(f"[bootstrap-index] GFF decomp -> {gff_decomp}")
        _decompress_gz(gff_gz, gff_decomp)

    if not (gff_db.is_file() and gff_db.stat().st_size > 0):
        import gffutils

        print(f"[bootstrap-index] gffutils DB -> {gff_db} (may take several minutes)")
        gffutils.create_db(
            str(gff_decomp),
            str(gff_db),
            id_spec={"gene": "gene_name", "transcript": "transcript_id"},
            merge_strategy="create_unique",
        )

    if gff_db_alias.is_symlink() or gff_db_alias.exists():
        try:
            if gff_db_alias.is_symlink() and gff_db_alias.resolve() == gff_db.resolve():
                pass
            elif gff_db_alias.is_file() and gff_db_alias.samefile(gff_db):
                pass
            else:
                gff_db_alias.unlink(missing_ok=True)
                gff_db_alias.symlink_to(gff_db.name)
        except OSError:
            gff_db_alias.unlink(missing_ok=True)
            gff_db_alias.symlink_to(gff_db.name)
    else:
        gff_db_alias.symlink_to(gff_db.name)

    print("[bootstrap-index] OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
