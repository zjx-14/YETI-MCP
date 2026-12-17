"""Shared definition of the single-cell mini demos.

The chromosome reference is Mini Reference v2 (complete chr19). These demos
do not download another genome, a genome-wide FIMO cache, or GWAS summary
statistics.
"""

from __future__ import annotations

CHROM = "chr19"
CHROM_LENGTH = 58_617_616
REFERENCE_VERSION = "v2"
REFERENCE_ARCHIVE = "yeti-mini-reference-v2.tar.gz"

# Three motifs already packaged in the Mini Reference MEME file.
# CTCF is present in every selected cell type. CEBPB is a myeloid regulator
# (Mono). BCL11A is an erythroid regulator (Ery) that is also used in HSC.
# SPIB, PAX5, and EBF1 are in the same MEME file but are B-lymphoid motifs,
# so they are not the three TFs for Ery, Mono, and HSC.
TFS = (
    {"name": "CTCF", "accession": "MA0139.2"},
    {"name": "CEBPB", "accession": "MA0466.4"},
    {"name": "BCL11A", "accession": "MA2324.1"},
)

# Unprofiled recommend(assay=scATAC, compute=cpu, gpu_available=False, goal=balanced).
# The runner calls recommend_caller on the prepared BAM and uses that caller.
STRATEGY_CALLER = {
    "motif-agnostic": "DNase2TF",
    "motif-informed": "TOBIAS",
}

# Three biologically distinct BM_CD34 types (Zenodo 6383269). Classes are
# declared by this demo's cell_class.tsv; summarize_run is given that file
# and does not infer them from the name.
BMMC_CELL_TYPES = ("Ery", "Mono", "HSC")
BMMC_CELL_CLASS = {
    "Ery": "erythroid",
    "Mono": "myeloid",
    "HSC": "progenitor",
}

# Cell Ranger fragment files are already shifted. The demo states that explicitly.
PRE_SHIFTED = "4/-5"

# scATAC fragment TSVs often report modal_read_length=1 (Tn5 cut site). PeakSeq
# merlen must match library insert size, not that modal.
PEAKSEQ_MERLEN = 36

DATASETS = {
    "scatac": {
        "label": "scATAC",
        "assay": "scATAC",
        "cell_line": "GM12878",
        "mode": "library",
        "directory": "data/scatac",
        "request": "config/request_scatac.txt",
        "source": "GEO GSM4156592 / GSE140203 GM12878 scATAC fragments, chr19 rows only",
    },
    "bmmc": {
        "label": "BMMC",
        "assay": "scATAC",
        "cell_line": "",
        "mode": "by-celltype",
        "directory": "data/bmmc",
        "request": "config/request_bmmc.txt",
        "source": (
            "Zenodo 6383269 BM_CD34 scATAC fragments, chr19 rows, "
            "cell types Ery, Mono, and HSC"
        ),
    },
}

# LDSC can subset one phenotype and one chromosome of an existing baseline-LD
# bundle. That bundle is a published 1000 Genomes LD-score reference (about
# 64 MB for one chromosome of the published files, about 3.2 GB for all
# autosomes). It is not something the chr19 FASTA can be turned into: a FASTA
# has no SNPs, alleles, or LD scores. These demos therefore do not run LDSC,
# fine-mapping, or g-chromVAR.
GWAS_SKIPPED = (
    "GWAS enrichment is not part of this demo. Summary statistics can be split "
    "by phenotype and chromosome, but LDSC also needs the published baseline LD "
    "scores. Those scores cannot be built from the chr19 FASTA."
)


def tf_names() -> list[str]:
    return [row["name"] for row in TFS]


def accession_by_name() -> dict[str, str]:
    return {row["name"]: row["accession"] for row in TFS}


def extract_three_motif_meme(source: str) -> str:
    """Return a MEME document containing only the three demo motifs."""
    parts = source.split("\nMOTIF ")
    if "MEME version" not in parts[0]:
        raise ValueError("motif file is not MEME")
    blocks = {}
    for part in parts[1:]:
        accession = part.split()[0]
        block = "MOTIF " + part
        if not block.endswith("\n"):
            block += "\n"
        blocks[accession] = block
    missing = [row["accession"] for row in TFS if row["accession"] not in blocks]
    if missing:
        raise ValueError("Mini Reference MEME is missing: " + ", ".join(missing))
    lines = [
        "MEME version 4\n",
        "\nALPHABET= ACGT\n\nstrands: + -\n\n",
        "Background letter frequencies\nA 0.25 C 0.25 G 0.25 T 0.25\n\n",
    ]
    for row in TFS:
        lines.append(blocks[row["accession"]])
        if not blocks[row["accession"]].endswith("\n\n"):
            lines.append("\n")
    return "".join(lines)


def meme_to_transfac(meme_text: str) -> str:
    """Write the same MEME probabilities as JASPAR TRANSFAC blocks.

    The motif stage reads TRANSFAC ID and AC lines. The probabilities are the
    MEME rows already in the Mini Reference; this does not invent a motif.
    """
    blocks = []
    for part in meme_text.split("\nMOTIF ")[1:]:
        header, _, rest = part.partition("\n")
        tokens = header.split()
        if len(tokens) < 2:
            raise ValueError("MEME motif header has no name")
        accession, name = tokens[0], tokens[1]
        rows = []
        for line in rest.splitlines():
            fields = line.split()
            if len(fields) == 4 and all(_is_probability(item) for item in fields):
                rows.append(fields)
            elif rows:
                break
        if not rows:
            raise ValueError(f"{accession} has no probability matrix")
        lines = [
            f"AC {accession}",
            "XX",
            f"ID {name}",
            "XX",
            "P0\tA\tC\tG\tT",
        ]
        for index, fields in enumerate(rows, start=1):
            lines.append(f"{index:02d}\t" + "\t".join(fields))
        lines.extend(["XX", "//"])
        blocks.append("\n".join(lines))
    if not blocks:
        raise ValueError("MEME file has no motifs")
    return "\n".join(blocks) + "\n"


def _is_probability(token: str) -> bool:
    try:
        float(token)
    except ValueError:
        return False
    return True
