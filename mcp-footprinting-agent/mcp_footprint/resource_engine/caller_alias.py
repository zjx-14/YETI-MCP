"""Display names in benchmark tables -> registry caller."""

from __future__ import annotations

CALLER = {
    "DNase2TF": "DNase2TF",
    "RGT-HINT": "HINT",
    "HINT": "HINT",
    "HINT-ATAC": "HINT",
    "Footprint-tools": "Footprint-tools",
    "Footprint-tools(vierstra)": "Footprint-tools",
    "ACCESS-ATAC": "ACCESS-ATAC",
    "ChromBPNet": "ChromBPNet",
    "scPrinter": "scPrinter",
    "PRINT / seq2PRINT": "scPrinter",
    "PRINT": "scPrinter",
    "Neph": "Neph",
    "Neph(footprinting2012)": "Neph",
    "Wellington": "Wellington",
    "CENTIPEDE": "CENTIPEDE",
    "MILLIPEDE": "MILLIPEDE",
    "PIQ": "PIQ",
    "FLR": "FLR",
    "FLR(FootprintMixture)": "FLR",
    "BinDNase": "BinDNase",
    "msCentipede": "msCentipede",
    "TOBIAS": "TOBIAS",
    "TRACE": "TRACE",
    "TRACE_denovo": "Boyle",
    "Boyle(TRACE_denovo)": "Boyle",
    "TraceBIND": "TraceBIND",
}


def normalize_caller(name: str) -> str:
    return CALLER.get(name.strip(), name.strip())