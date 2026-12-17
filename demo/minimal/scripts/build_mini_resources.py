#!/usr/bin/env python3
"""Developer-side builder for the demo Mini Reference and example dataset.

Normal setup does not run this script. It downloads the archives this script
writes. Inputs are the original UCSC chromosome and the original ENCODE files.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import shutil
import sys
import tarfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
AGENT = REPO / "mcp-footprinting-agent"

CHROM = "chr19"
CHROM_LENGTH = 58_617_616
START = 45_200_000  # 0-based, half-open
END = 45_800_000
ASSEMBLY = "GRCh38"
UCSC_ASSEMBLY = "hg38"
UCSC_CHR_URL = "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/chromosomes/chr19.fa.gz"
UCSC_CHR_MD5 = "5668c1a7edca32cc5d68bbeb26061d81"
UCSC_SIZES_URL = "https://hgdownload.soe.ucsc.edu/goldenPath/hg38/bigZips/hg38.chrom.sizes"
JASPAR_URL = (
    "https://jaspar.elixir.no/download/data/2026/CORE/"
    "JASPAR2026_CORE_vertebrates_non-redundant_pfms_meme.txt"
)
JASPAR_SHA256 = "ae4f77a17256c7b8b7b73402810c1ecf4fc411e9ad7832cdc87d586dee9a4a15"
BLACKLIST_URL = "https://github.com/Boyle-Lab/Blacklist/raw/master/lists/hg38-blacklist.v2.bed.gz"
BAM_URL = "https://www.encodeproject.org/files/ENCFF415FEC/@@download/ENCFF415FEC.bam"
BAM_MD5 = "aca6bde5b395777573e7cf94a04c2024"
PEAKS_URL = "https://www.encodeproject.org/files/ENCFF346CZA/@@download/ENCFF346CZA.bed.gz"
PEAKS_MD5 = "2cf377c1abc07dc99d7b9767fa965792"
EXPERIMENT = "ENCSR095QNB"
GEO = "GSE170245"
MOTIF_IDS = (
    "MA0139.2",  # CTCF
    "MA0081.3",  # SPIB
    "MA0466.4",  # CEBPB
    "MA0105.4",  # NFKB1
    "MA0107.1",  # RELA
    "MA1419.2",  # IRF4
    "MA0014.4",  # PAX5
    "MA0154.5",  # EBF1
    "MA1634.2",  # BATF
    "MA0492.2",  # JUND
    "MA0684.3",  # RUNX3
    "MA2324.1",  # BCL11A
)
REF_VERSION = "v1"
DATA_VERSION = "v1"
ZENODO_RECORD = "https://zenodo.org/records/24452059"
ZENODO_FILES = f"{ZENODO_RECORD}/files"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def md5_file(path: Path) -> str:
    digest = hashlib.md5()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def fail(message: str) -> None:
    print(f"ERROR: {message}", file=sys.stderr)
    raise SystemExit(1)


def read_fasta_sequence(path: Path) -> str:
    opener = gzip.open if path.suffix == ".gz" else open
    sequence: list[str] = []
    name = ""
    with opener(path, "rt") as handle:
        for line in handle:
            if line.startswith(">"):
                if name:
                    break
                name = line[1:].split()[0]
                if name != CHROM:
                    fail(f"expected {CHROM} in {path}, found {name}")
                continue
            sequence.append(line.strip())
    text = "".join(sequence)
    if len(text) != CHROM_LENGTH:
        fail(f"{CHROM} length is {len(text)}, expected {CHROM_LENGTH}")
    return text


def write_full_fasta(sequence: str, dest: Path) -> dict[str, str]:
    if len(sequence) != CHROM_LENGTH or set(sequence) <= {"N"}:
        fail("full chromosome sequence is empty or the wrong length")
    dest.parent.mkdir(parents=True, exist_ok=True)
    width = 60
    with dest.open("w") as handle:
        handle.write(f">{CHROM}\n")
        offset = handle.tell()
        for index in range(0, CHROM_LENGTH, width):
            handle.write(sequence[index:index + width] + "\n")
    fai = dest.with_suffix(dest.suffix + ".fai")
    fai.write_text(f"{CHROM}\t{CHROM_LENGTH}\t{offset}\t{width}\t{width + 1}\n")
    return {"fasta_offset": str(offset), "line_bases": str(width)}


def write_padded_fasta(sequence: str, dest: Path) -> dict[str, str]:
    window = sequence[START:END]
    if not window or set(window) == {"N"}:
        fail("selected window has no sequence")
    dest.parent.mkdir(parents=True, exist_ok=True)
    width = 60
    with dest.open("w") as handle:
        handle.write(f">{CHROM}\n")
        offset = handle.tell()
        for index in range(0, CHROM_LENGTH, width):
            if index + width <= START or index >= END:
                chunk = "N" * min(width, CHROM_LENGTH - index)
            else:
                piece = []
                for base_index in range(index, min(index + width, CHROM_LENGTH)):
                    piece.append(sequence[base_index] if START <= base_index < END else "N")
                chunk = "".join(piece)
            handle.write(chunk + "\n")
    fai = dest.with_suffix(dest.suffix + ".fai")
    fai.write_text(f"{CHROM}\t{CHROM_LENGTH}\t{offset}\t{width}\t{width + 1}\n")
    # Spot-check the window against the original chromosome.
    stored = []
    with dest.open() as handle:
        next(handle)
        for line in handle:
            stored.append(line.strip())
    joined = "".join(stored)
    if joined[START:END] != window:
        fail("padded FASTA window does not match the UCSC chromosome")
    if len(joined) != CHROM_LENGTH:
        fail("padded FASTA length drifted")
    return {"fasta_offset": str(offset), "line_bases": str(width)}


def meme_blocks(path: Path) -> dict[str, str]:
    text = path.read_text()
    blocks: dict[str, str] = {}
    parts = text.split("\nMOTIF ")
    header = parts[0]
    if "MEME version" not in header:
        fail(f"{path} is not a MEME file")
    for part in parts[1:]:
        accession = part.split()[0]
        blocks[accession] = "MOTIF " + part
        if not blocks[accession].endswith("\n"):
            blocks[accession] += "\n"
    return blocks


def write_motif_subset(source: Path, dest: Path) -> list[str]:
    blocks = meme_blocks(source)
    missing = [item for item in MOTIF_IDS if item not in blocks]
    if missing:
        fail("JASPAR file is missing motif accessions: " + ", ".join(missing))
    names = []
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w") as handle:
        handle.write("MEME version 4\n\nALPHABET= ACGT\n\nstrands: + -\n\n")
        handle.write(
            "Background letter frequencies\nA 0.25 C 0.25 G 0.25 T 0.25\n\n"
        )
        for accession in MOTIF_IDS:
            block = blocks[accession]
            names.append(block.split("\n", 1)[0])
            handle.write(block)
            if not block.endswith("\n\n"):
                handle.write("\n")
    return names


def subset_blacklist(source_gz: Path, dest: Path, start: int, end: int) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    kept = 0
    with gzip.open(source_gz, "rt") as src, dest.open("w") as out:
        for line in src:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 3 or fields[0] != CHROM:
                continue
            interval_start, interval_end = int(fields[1]), int(fields[2])
            if interval_end <= start or interval_start >= end:
                continue
            out.write(line if line.endswith("\n") else line + "\n")
            kept += 1
    return kept


def subset_peaks(source_gz: Path, dest: Path, start: int, end: int) -> int:
    dest.parent.mkdir(parents=True, exist_ok=True)
    kept = 0
    with gzip.open(source_gz, "rt") as src, dest.open("w") as out:
        for line in src:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            fields = line.rstrip("\n").split("\t")
            if len(fields) < 3 or fields[0] != CHROM:
                continue
            interval_start, interval_end = int(fields[1]), int(fields[2])
            if interval_start < start or interval_end > end:
                continue
            if interval_end - interval_start < 80:
                continue
            out.write("\t".join(fields) + "\n")
            kept += 1
    if kept < 20:
        fail(f"only {kept} peaks on {CHROM}; refusing to package an empty example")
    return kept


def slice_bam(source: Path, dest: Path, start: int, end: int) -> dict[str, int]:
    try:
        import pysam
    except ImportError as exc:
        fail(f"pysam is required to slice the BAM ({exc}). Install it for this build only.")
    if not Path(str(source) + ".bai").is_file() and not Path(str(source) + ".csi").is_file():
        print("indexing the source BAM (developer step, full file already downloaded)")
        pysam.index(str(source))
    header = pysam.AlignmentFile(str(source), "rb")
    seen = {sq["SN"]: sq["LN"] for sq in header.header["SQ"]}
    if CHROM not in seen:
        fail(f"BAM has no {CHROM} sequence. Names: {list(seen)[:8]}")
    if int(seen[CHROM]) != CHROM_LENGTH:
        fail(f"BAM {CHROM} length {seen[CHROM]} != UCSC {CHROM_LENGTH}")
    # Keep the source header. Rewriting it to one contig changes reference
    # ids and makes pysam reject the original reads.
    dest.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    mapped = 0
    with pysam.AlignmentFile(str(dest), "wb", header=header.header) as out:
        for read in header.fetch(CHROM, start, end):
            out.write(read)
            written += 1
            if not read.is_unmapped:
                mapped += 1
    header.close()
    if mapped < 1000:
        fail(f"only {mapped} mapped reads in the window; the example has too little signal")
    pysam.index(str(dest))
    return {"records": written, "mapped_reads": mapped}


def file_record(path: Path, root: Path) -> dict[str, object]:
    return {
        "path": str(path.relative_to(root)),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def pack(tree: Path, archive: Path) -> None:
    archive.parent.mkdir(parents=True, exist_ok=True)
    if archive.exists():
        archive.unlink()
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(tree, arcname=tree.name)


def resource_row(name: str, version: str, filename: str, destination: str, kind: str) -> dict[str, object]:
    path = ROOT / "dist" / filename
    return {
        "name": name,
        "type": kind,
        "version": version,
        "source": f"{ZENODO_FILES}/{filename}?download=1",
        "filename": filename,
        "destination": destination,
        "sha256": sha256_file(path),
        "md5": md5_file(path),
        "bytes": path.stat().st_size,
        "genomes": [UCSC_ASSEMBLY],
        "dependencies": [],
        "mandatory": True,
        "validation": "sha256",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source_dir", nargs="?", default="/tmp/yeti-demo-dev")
    parser.add_argument("--version", choices=("v1", "v2"), default="v2")
    args = parser.parse_args()
    source_dir = Path(args.source_dir)
    full_chromosome = args.version == "v2"
    region_start = 0 if full_chromosome else START
    region_end = CHROM_LENGTH if full_chromosome else END
    ref_version = args.version
    data_version = args.version
    chrom_gz = source_dir / "chr19.fa.gz"
    jaspar = source_dir / "jaspar.meme"
    blacklist = source_dir / "blacklist.bed.gz"
    bam = source_dir / "ENCFF415FEC.bam"
    peaks = source_dir / "ENCFF346CZA.bed.gz"
    for path in (chrom_gz, jaspar, blacklist, bam, peaks):
        if not path.is_file() or path.stat().st_size == 0:
            fail(f"missing developer input {path}")
    if md5_file(chrom_gz) != UCSC_CHR_MD5:
        fail("chr19.fa.gz md5 does not match the UCSC md5sum.txt value")
    if sha256_file(jaspar) != JASPAR_SHA256:
        fail("JASPAR MEME sha256 does not match config/download.yaml")
    if md5_file(peaks) != PEAKS_MD5:
        fail("ENCFF346CZA.bed.gz md5 does not match the ENCODE catalog")
    if bam.stat().st_size != 2_515_550_487:
        fail(f"ENCFF415FEC.bam is {bam.stat().st_size} bytes, ENCODE reports 2515550487")
    if md5_file(bam) != BAM_MD5:
        fail("ENCFF415FEC.bam md5 does not match ENCODE")

    work = ROOT / "build"
    if work.exists():
        shutil.rmtree(work)
    ref_root = work / "mini_reference"
    data_root = work / "dataset"
    print("reading UCSC chr19")
    sequence = read_fasta_sequence(chrom_gz)
    if full_chromosome:
        fasta_meta = write_full_fasta(sequence, ref_root / "genome.fa")
        outside = "none; the packaged FASTA is the complete UCSC chromosome"
        sequence_note = "complete UCSC chr19"
    else:
        fasta_meta = write_padded_fasta(sequence, ref_root / "genome.fa")
        outside = "N padding so chr19 coordinates match GRCh38"
        sequence_note = "UCSC chr19 bases"
    (ref_root / "genome.sizes").write_text(f"{CHROM}\t{CHROM_LENGTH}\n")
    motif_names = write_motif_subset(jaspar, ref_root / "motifs" / "jaspar2026_mini.meme")
    blacklist_n = subset_blacklist(
        blacklist, ref_root / "annotation" / "blacklist.bed", region_start, region_end,
    )
    (ref_root / "indexes").mkdir()
    (ref_root / "indexes" / "README").write_text(
        "genome.fa.fai is next to genome.fa. TOBIAS does not need a second index "
        "for this demo. No BWA index is included.\n"
    )
    print("slicing BAM")
    bam_name = "ENCFF415FEC.chr19.bam" if full_chromosome else "ENCFF415FEC.chr19_window.bam"
    peak_name = "ENCFF346CZA.chr19.narrowPeak" if full_chromosome else "ENCFF346CZA.chr19_window.narrowPeak"
    bam_stats = slice_bam(bam, data_root / bam_name, region_start, region_end)
    peak_n = subset_peaks(peaks, data_root / peak_name, region_start, region_end)
    ref_files = [
        file_record(path, ref_root)
        for path in sorted(ref_root.rglob("*"))
        if path.is_file() and path.name != "manifest.json"
    ]
    data_files = [
        file_record(path, data_root)
        for path in sorted(data_root.rglob("*"))
        if path.is_file() and path.name != "manifest.json"
    ]
    ref_manifest = {
        "mini_reference_version": ref_version,
        "sequence_coverage": "complete_chromosome" if full_chromosome else "window_with_n_padding",
        "original_reference_source": UCSC_CHR_URL,
        "original_reference_md5": UCSC_CHR_MD5,
        "chromosome_sizes_source": UCSC_SIZES_URL,
        "assembly": ASSEMBLY,
        "ucsc_assembly": UCSC_ASSEMBLY,
        "chromosomes": [CHROM],
        "regions": [{
            "chrom": CHROM,
            "start_0based": region_start,
            "end_0based": region_end,
            "length": CHROM_LENGTH,
            "coordinate_convention": "0-based half-open, same as BED and BAM",
            "sequence": sequence_note,
            "outside_region": outside,
        }],
        "fasta_layout": fasta_meta,
        "index_software": "demo/minimal/scripts/build_mini_resources.py (samtools-compatible .fai, 60-column FASTA)",
        "motifs": {
            "source": JASPAR_URL,
            "source_sha256": JASPAR_SHA256,
            "included": motif_names,
            "limitation": "12 JASPAR 2026 CORE motifs, not the full vertebrate collection",
        },
        "blacklist": {
            "source": BLACKLIST_URL,
            "intervals_overlapping_chromosome": blacklist_n,
        },
        "files": ref_files,
        "supported_assays": ["ATAC-seq"],
        "supported_callers": ["the caller recommend_caller returns for goal=balanced"],
        "dataset_compatibility": {
            "experiment": EXPERIMENT,
            "geo": GEO,
            "bam": "ENCFF415FEC",
            "peaks": "ENCFF346CZA",
            "region": f"{CHROM}:{region_start}-{region_end}",
        },
        "known_limitations": (
            [
                "Only chr19 is present. Bias correction and background estimates are chromosome-scale, not genome-wide.",
                "The motif file is a 12-motif subset, not the full JASPAR collection.",
                "Do not use these results as a production benchmark.",
            ]
            if full_chromosome
            else [
                "Sequence outside the window is N. Background, bias, and genome-wide normalization are not the full-genome versions.",
                "Only chr19 is present.",
                "The motif file is a 12-motif subset.",
                "Do not use these results as a production benchmark.",
            ]
        ),
    }
    data_manifest = {
        "dataset_version": data_version,
        "experiment": EXPERIMENT,
        "geo": GEO,
        "assay": "ATAC-seq",
        "cell_type": "GM12878",
        "assembly": ASSEMBLY,
        "lab": "Michael Snyder, Stanford",
        "encode_award": "UM1HG009442",
        "bam_accession": "ENCFF415FEC",
        "bam_url": BAM_URL,
        "bam_md5": BAM_MD5,
        "bam_bytes_full": 2_515_550_487,
        "peaks_accession": "ENCFF346CZA",
        "peaks_url": PEAKS_URL,
        "peaks_md5": PEAKS_MD5,
        "input_format": "BAM + narrowPeak",
        "region": {"chrom": CHROM, "start_0based": region_start, "end_0based": region_end},
        "read_counts": bam_stats,
        "peak_count": peak_n,
        "derived": "BAM slice and peak filter were produced from the original files. The BAM index was generated with pysam/htslib from that slice.",
        "files": data_files,
        "reference_compatibility": f"yeti-mini-reference-{ref_version}",
    }
    (ref_root / "manifest.json").write_text(json.dumps(ref_manifest, indent=2) + "\n")
    (data_root / "manifest.json").write_text(json.dumps(data_manifest, indent=2) + "\n")
    ref_archive = ROOT / "dist" / f"yeti-mini-reference-{ref_version}.tar.gz"
    data_archive = ROOT / "dist" / f"yeti-demo-dataset-{data_version}.tar.gz"
    pack(ref_root, ref_archive)
    pack(data_root, data_archive)
    manifest = {
        "schema_version": 1,
        "demo": "minimal",
        "objective": {
            "assay": "ATAC-seq",
            "genome": UCSC_ASSEMBLY,
            "goal": "balanced",
            "compute": "cpu",
            "gpu_available": False,
            "cell_line": "GM12878",
            "region": f"{CHROM}:{region_start}-{region_end}",
            "pre_shifted": "0",
            "max_motifs": len(MOTIF_IDS),
            "request_file": "config/request.txt",
        },
        "resources": [
            resource_row(
                "mini_reference",
                ref_version,
                ref_archive.name,
                f"dist/{ref_archive.name}",
                "reference_archive",
            ),
            resource_row(
                "example_dataset",
                data_version,
                data_archive.name,
                f"dist/{data_archive.name}",
                "dataset_archive",
            ),
        ],
        "publication": {
            "location": ZENODO_RECORD,
            "note": (
                "Anonymous downloads use the public Zenodo record "
                "10.5281/zenodo.24452059. setup verifies SHA256 before extraction "
                "and does not substitute demo/minimal/dist. A developer diagnostic "
                "can set YETI_DEMO_ALLOW_LOCAL_ARCHIVE=1; that is not a release install."
            ),
        },
    }
    (ROOT / "resources" / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    print(json.dumps({
        "reference_archive": str(ref_archive),
        "reference_bytes": ref_archive.stat().st_size,
        "dataset_archive": str(data_archive),
        "dataset_bytes": data_archive.stat().st_size,
        "peaks": peak_n,
        "mapped_reads": bam_stats["mapped_reads"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
