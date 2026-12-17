#!/usr/bin/env python3
"""Run seq2PRINT de novo motif discovery and FiNeMo hit calling."""

from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import threading
import time
from pathlib import Path


def require_file(label: str, path: Path) -> None:
    if not path.is_file() or path.stat().st_size == 0:
        raise FileNotFoundError(f"{label} missing or empty: {path}")


def link_input(source: Path, target: Path) -> None:
    source = source.resolve()
    if target.is_symlink() and target.resolve() == source:
        return
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"refusing to replace step 4.8 input: {target}")
    target.symlink_to(source)


def patch_indexed_fasta(scp: object, cache: Path) -> Path:
    fasta = cache / "gencode_v41_GRCh38.fa.gz.decomp"
    require_file("decompressed FASTA", fasta)
    require_file("FASTA index", Path(f"{fasta}.fai"))
    genome = scp.genome.hg38
    genome_cls = type(genome)
    genome_cls.fetch_fa = lambda self: str(fasta)
    return fasta


class Heartbeat:
    def __init__(self, label: str, interval: int) -> None:
        self.label = label
        self.interval = interval
        self.started = time.monotonic()
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self.stop_event.wait(self.interval):
            elapsed = int(time.monotonic() - self.started)
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            print(f"[progress] phase={self.label} elapsed_sec={elapsed} max_rss_kb={rss}", flush=True)

    def __enter__(self) -> "Heartbeat":
        print(f"[start] phase={self.label}", flush=True)
        self.thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop_event.set()
        self.thread.join()
        elapsed = int(time.monotonic() - self.started)
        print(f"[finish] phase={self.label} elapsed_sec={elapsed}", flush=True)


def run(args: argparse.Namespace) -> None:
    os.environ["SCPRINTER_DATA"] = str(args.cache.resolve())
    os.environ.setdefault("NUMBA_CACHE_DIR", "/tmp/scprinter_numba_cache")
    os.environ.setdefault("MPLCONFIGDIR", "/tmp/scprinter_matplotlib_cache")
    Path(os.environ["NUMBA_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(os.environ["MPLCONFIGDIR"]).mkdir(parents=True, exist_ok=True)

    import h5py
    import scprinter as scp

    require_file("trained seq2PRINT model", args.model)
    require_file("seq2PRINT regions", args.regions)
    fasta = patch_indexed_fasta(scp, args.cache)

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    model = output / "model.pt"
    regions = output / "regions.bed"
    link_input(args.model, model)
    link_input(args.regions, regions)

    modisco = output / "modisco.footprint.h5"
    attr_key = "step48_footprint"
    attr = Path(f"{model}_{attr_key}") / "hypo.just_sum.shap_hypo_0-30_.0.85.npz"
    ohe = Path(f"{regions}_ohe.npz")
    finemo_dir = output / "finemo_footprint"

    started = time.time()
    with Heartbeat("attribution_and_modisco", args.progress_every):
        scp.tl.seq_denovo_seq2print(
            model_path=str(model),
            region_path=str(regions),
            genome=scp.genome.hg38,
            gpus=[args.gpu],
            preset="footprint",
            n_seqlets=args.n_seqlets,
            modisco_window=args.window,
            save_path=str(modisco),
            overwrite=args.overwrite,
            verbose=True,
            launch=True,
            attr_key=attr_key,
        )
    require_file("one-hot TF-MoDISco input", ohe)
    require_file("footprint attribution array", attr)
    require_file("TF-MoDISco output", modisco)
    with h5py.File(modisco, "r") as handle:
        if not list(handle.keys()):
            raise RuntimeError(f"TF-MoDISco HDF5 has no groups: {modisco}")

    with Heartbeat("finemo", args.progress_every):
        hits = scp.tl.seq_denovo_callhits(
            modisco_output=str(modisco),
            model_path=str(model),
            region_path=str(regions),
            region_width=args.window,
            device=f"cuda:{args.gpu}",
            attr_key=attr_key,
            preset="footprint",
            save_path=str(finemo_dir),
            overwrite=args.overwrite,
            verbose=True,
            launch=True,
            return_hits=True,
            genome=scp.genome.hg38,
        )
    raw_hits = finemo_dir / "hits.tsv"
    require_file("FiNeMo hits", raw_hits)
    if hits is None or hits.empty:
        raise RuntimeError(f"FiNeMo returned no hits: {raw_hits}")

    hits_tsv = output / f"{args.sample}.finemo_hits.tsv.gz"
    hits_bed = output / f"{args.sample}.finemo_hits.bed"
    hits.to_csv(hits_tsv, sep="\t", index=False, compression="gzip")
    bed = hits[["chr", "start", "end", "motif_name", "hit_coefficient", "strand"]]
    bed.to_csv(hits_bed, sep="\t", index=False, header=False)
    require_file("genomic FiNeMo hit table", hits_tsv)
    require_file("genomic FiNeMo BED", hits_bed)

    marker = output / "step4_8.complete.json"
    payload = {
        "status": "complete",
        "sample": args.sample,
        "model": str(args.model.resolve()),
        "regions": str(args.regions.resolve()),
        "indexed_fasta": str(fasta.resolve()),
        "n_seqlets": args.n_seqlets,
        "window": args.window,
        "n_hits": int(len(hits)),
        "modisco": str(modisco),
        "raw_hits": str(raw_hits),
        "hits_tsv_gz": str(hits_tsv),
        "hits_bed": str(hits_bed),
        "elapsed_sec": round(time.time() - started, 3),
        "max_rss_kb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
    }
    marker.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"[complete] marker={marker} n_hits={len(hits)}", flush=True)


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sample", required=True)
    p.add_argument("--model", type=Path, required=True)
    p.add_argument("--regions", type=Path, required=True)
    p.add_argument("--cache", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--gpu", type=int, default=0)
    p.add_argument("--n-seqlets", type=int, default=1_000_000)
    p.add_argument("--window", type=int, default=1000)
    p.add_argument("--progress-every", type=int, default=300)
    p.add_argument("--overwrite", action="store_true")
    return p


if __name__ == "__main__":
    run(parser().parse_args())
