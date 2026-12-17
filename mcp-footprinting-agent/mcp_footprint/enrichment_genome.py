"""Check that enrichment inputs use the same genome as the run.

Interval files are compared with the reference chromosome names. Summary
statistics are compared with the LD reference BIM when SNP ids overlap.
A chromosome-prefix difference is rewritten. An assembly difference is
lifted only when a chain file is configured. Otherwise the caller must
supply a file that already matches.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from .genome_refs import canonical_genome_build

ENRICHMENT_STAGES = frozenset({"ldsc", "finemapping", "gchromvar"})
_MIN_SNP_OVERLAP = 8
_MATCH_FRACTION = 0.8


def chrom_key(name: str) -> str:
    text = (name or "").strip()
    if text.lower().startswith("chr"):
        text = text[3:]
    if text.upper() in {"M", "MT"}:
        return "MT"
    return text


def assess_chroms(query: set[str], reference: set[str]) -> str:
    """Return match, prefix, mismatch, or empty."""
    got = {c.strip() for c in query if c and c.strip() and not c.startswith("#")}
    ref = {c.strip() for c in reference if c and c.strip()}
    if not got or not ref:
        return "empty"
    if got <= ref:
        return "match"
    if {chrom_key(c) for c in got} <= {chrom_key(c) for c in ref}:
        return "prefix"
    return "mismatch"


def position_agreement(n_compared: int, n_matched: int) -> str:
    """Return match, mismatch, or unknown from an LD-reference SNP check."""
    if n_compared < _MIN_SNP_OVERLAP:
        return "unknown"
    if n_matched / n_compared >= _MATCH_FRACTION:
        return "match"
    return "mismatch"


def build_in_name(path: str) -> str | None:
    low = path.lower().replace("_", "")
    if any(token in low for token in ("hg19", "grch37", "hs37d5", "b37")):
        return "hg19"
    if any(token in low for token in ("hg38", "grch38", "b38")):
        return "hg38"
    if "mm10" in low or "grcm38" in low:
        return "mm10"
    if "mm39" in low or "grcm39" in low:
        return "mm39"
    return None


def rewrite_chrom(name: str, reference_uses_chr: bool) -> str:
    key = chrom_key(name)
    if not key:
        return name
    if key == "MT":
        return "chrM" if reference_uses_chr else "MT"
    return f"chr{key}" if reference_uses_chr else key


def _bed_problem(path: str, status: str, target: str) -> dict[str, Any]:
    if status == "empty":
        detail = "chromosome names could not be read, so they cannot be compared with the reference"
    elif status == "prefix":
        detail = "chromosome names differ from the reference only by a chr prefix and can be renamed"
    else:
        detail = "chromosomes are not in the reference, and the difference is not a chr prefix"
    return {"path": path, "kind": "intervals", "status": status, "detail": detail,
            "target": target}


def _sumstats_problem(row: dict[str, Any], target: str, chain_ok: bool) -> dict[str, Any]:
    named = build_in_name(str(row.get("path") or ""))
    agreement = position_agreement(int(row.get("compared") or 0), int(row.get("matched") or 0))
    if named and named != target and agreement != "match":
        agreement = "mismatch" if agreement == "unknown" else agreement
    status = agreement
    alleles = bool(row.get("has_alleles", True))
    if not alleles:
        return {
            "path": row["path"], "kind": "sumstats", "status": "need_input", "target": target,
            "detail": (
                "The summary statistics have no effect and non-effect alleles. "
                "This is an incomplete conversion, and liftOver cannot restore dropped columns. "
                "Provide the original file with every column, then run a full liftOver."
            ),
        }
    if status == "match":
        return {"path": row["path"], "kind": "sumstats", "status": "match", "target": target}
    source = named or ("hg19" if target == "hg38" else "")
    if status == "mismatch" and chain_ok and source == "hg19" and target == "hg38":
        return {
            "path": row["path"], "kind": "sumstats", "status": "liftover", "target": target,
            "source": source,
            "chrom_col": row.get("chrom_col") or "",
            "pos_col": row.get("pos_col") or "",
            "detail": (
                f"SNP coordinates do not match the {target} LD reference. "
                "Every original column is kept; only chromosome and position are lifted to the target genome."
            ),
        }
    if status == "mismatch":
        detail = f"SNP coordinates do not match {target}, and no liftOver chain is available"
    else:
        detail = f"the LD reference cannot confirm that these coordinates belong to {target}"
    return {"path": row["path"], "kind": "sumstats", "status": "need_input",
            "detail": detail, "target": target}


def decide(facts: dict[str, Any], target: str) -> dict[str, Any]:
    """Turn probe facts into proceed, rewrite, liftover, or a request for new files."""
    build = canonical_genome_build(target)
    ref = set(facts.get("reference_chroms") or [])
    if not ref and (facts.get("beds") or facts.get("sumstats")):
        return {
            "ok": False,
            "needs_matching_input": True,
            "target_genome": build,
            "error": (
                f"chromosome names for genome {build} could not be read (chrom.sizes or a fasta index). "
                "Whether the enrichment input matches cannot be checked. Configure that genome, or provide a file that already matches."
            ),
            "files": [],
        }
    uses_chr = any(c.lower().startswith("chr") for c in ref)
    problems: list[dict[str, Any]] = []
    rewrites: list[dict[str, str]] = []
    lifts: list[dict[str, str]] = []
    chain_ok = bool(facts.get("chain_exists")) and bool(facts.get("chain"))
    for bed in facts.get("beds") or []:
        status = assess_chroms(set(bed.get("chroms") or []), ref)
        if status == "match":
            continue
        item = _bed_problem(str(bed.get("path") or ""), status, build)
        if status == "prefix":
            src = str(bed["path"])
            if bed.get("is_dir"):
                dest = src.rstrip("/") + f".{build}"
            else:
                dest = str(Path(src).with_name(Path(src).name + f".{build}.bed"))
            rewrites.append({
                "src": src, "dest": dest,
                "style": "chr" if uses_chr else "bare",
                "is_dir": bool(bed.get("is_dir")),
            })
            item["dest"] = dest
        problems.append(item)
    for row in facts.get("sumstats") or []:
        item = _sumstats_problem(row, build, chain_ok)
        if item["status"] == "match":
            continue
        if item["status"] == "liftover":
            src = str(row["path"])
            dest = str(Path(src).with_name(Path(src).stem + f".{build}.tsv.gz"))
            lifts.append({
                "src": src, "dest": dest, "chain": str(facts.get("chain") or ""),
                "chrom_col": str(item.get("chrom_col") or ""),
                "pos_col": str(item.get("pos_col") or ""),
                "source": str(item.get("source") or ""),
                "target": build,
            })
            item["dest"] = dest
        problems.append(item)
    blocking = [p for p in problems if p["status"] in {"mismatch", "empty", "need_input"}]
    if blocking:
        lines = [f"{p['path']}: {p['detail']}" for p in blocking]
        return {
            "ok": False,
            "needs_matching_input": True,
            "target_genome": build,
            "error": (
                f"Enrichment uses genome {build}. The inputs below do not match it and cannot be converted automatically. "
                "Provide files that match that genome before submitting.\n" + "\n".join(lines)
            ),
            "files": blocking,
        }
    notes = []
    if rewrites:
        notes.append("Chromosome names were rewritten to the reference before enrichment.")
    if lifts:
        notes.append(
            f"Summary statistics will be fully lifted to {build} (every column kept, only coordinates changed) before enrichment."
        )
    return {
        "ok": True,
        "target_genome": build,
        "rewrites": rewrites,
        "lifts": lifts,
        "notes": notes,
        "beds": {item["src"]: item["dest"] for item in rewrites},
        "sumstats": {item["src"]: item["dest"] for item in lifts},
    }


def attach_liftover(inner_cmd: str, lifts: list[dict[str, str]], script_path: str) -> str:
    """Run liftOver inside the enrichment container before the analysis command."""
    if not lifts:
        return inner_cmd
    marker = "bash -lc '"
    if inner_cmd.find(marker) < 0:
        marker = "bash -c '"
    steps = []
    updated = inner_cmd
    for lift in lifts:
        if not lift.get("chrom_col") or not lift.get("pos_col"):
            raise ValueError(f"cannot lift {lift.get('src')}: chromosome or position column is unknown")
        step = " ".join([
            "python3", shlex.quote(script_path),
            "--sumstats", shlex.quote(lift["src"]),
            "--out", shlex.quote(lift["dest"]),
            "--chain", shlex.quote(lift["chain"]),
            "--chrom-col", shlex.quote(lift["chrom_col"]),
            "--pos-col", shlex.quote(lift["pos_col"]),
        ])
        steps.append(step)
        updated = updated.replace(lift["src"], lift["dest"])
    marker_at = updated.find(marker)
    if marker_at < 0:
        raise ValueError("enrichment command has no bash -lc/-c payload to prepend liftOver")
    payload_at = marker_at + len(marker)
    prelude = " && ".join(steps) + " && "
    return updated[:payload_at] + prelude + updated[payload_at:]


def collect_facts(args: Any) -> dict[str, Any]:
    """Read reference names, BED chromosomes, and sumstats-versus-BIM agreement."""
    ref = _reference_chroms(args.chrom_sizes, args.fai)
    beds = [{"path": path, "chroms": sorted(_bed_chroms(path))} for path in args.bed or []]
    for directory in args.bed_dir or []:
        chroms: set[str] = set()
        for path in _beds_in(directory):
            chroms |= _bed_chroms(path)
        beds.append({"path": directory, "chroms": sorted(chroms), "is_dir": True})
    chain = args.chain or ""
    rows = []
    for path in args.sumstats or []:
        rows.append(_sumstats_fact(path, args.bim_template or ""))
    return {
        "reference_chroms": sorted(ref),
        "chain": chain,
        "chain_exists": bool(chain) and Path(chain).is_file(),
        "beds": beds,
        "sumstats": rows,
    }


def _reference_chroms(chrom_sizes: str, fai: str) -> set[str]:
    path = chrom_sizes if chrom_sizes and Path(chrom_sizes).is_file() else ""
    if not path and fai and Path(fai).is_file():
        path = fai
    if not path and fai:
        candidate = fai + ".fai" if not fai.endswith(".fai") else fai
        if Path(candidate).is_file():
            path = candidate
    names: set[str] = set()
    if not path:
        return names
    with Path(path).open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.strip() and not line.startswith("#"):
                names.add(line.split()[0])
    return names


def _bed_chroms(path: str) -> set[str]:
    names: set[str] = set()
    opener = _open_text(path)
    with opener as fh:
        for i, line in enumerate(fh):
            if i >= 400:
                break
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            names.add(line.split()[0])
    return names


def _beds_in(directory: str) -> list[str]:
    root = Path(directory)
    if not root.is_dir():
        return []
    found = []
    for path in sorted(root.iterdir()):
        name = path.name.lower()
        if path.is_file() and (name.endswith(".bed") or name.endswith(".bed.gz") or name.endswith(".narrowpeak")):
            found.append(str(path))
    return found


def _open_text(path: str):
    import gzip
    if path.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return Path(path).open(encoding="utf-8", errors="replace")


def _sumstats_fact(path: str, bim_template: str) -> dict[str, Any]:
    chrom_col, pos_col, snp_col, samples = _sample_sumstats(path)
    compared = matched = 0
    if bim_template and samples:
        want = {row[0] for row in samples}
        found = _bim_positions(bim_template, samples)
        for rsid, _chrom, pos in samples:
            if rsid in found:
                compared += 1
                if abs(found[rsid] - pos) <= 2:
                    matched += 1
        del want
    scan = scan_sumstats_chromosomes(path)
    return {
        "path": path,
        "chrom_col": chrom_col,
        "pos_col": pos_col,
        "snp_col": snp_col,
        "compared": compared,
        "matched": matched,
        "has_alleles": _header_has_alleles(path),
        "chrom_scan": scan,
        "chroms": list(scan.get("chroms") or []),
    }


def _open_scan(path: str):
    """Strict text. A decode or gzip error is a failed scan, not a partial result."""
    import gzip
    if str(path).lower().endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8")
    return open(path, encoding="utf-8")


def _chrom_column(header: list[str]) -> int | str | None:
    """Match a known chromosome header. Two matches are ambiguous; no index is guessed."""
    positions: dict[str, int] = {}
    for index, name in enumerate(header):
        key = name.strip().casefold()
        if not key:
            continue
        if key in positions:
            return "ambiguous"
        positions[key] = index
    found = [
        positions[name.casefold()]
        for name in _CHROM_COLS
        if name.casefold() in positions
    ]
    unique = list(dict.fromkeys(found))
    if not unique:
        return None
    if len(unique) > 1:
        return "ambiguous"
    return unique[0]


def scan_sumstats_chromosomes(path: str) -> dict[str, Any]:
    """Read every data row. A missing chromosome column is not guessed."""
    try:
        handle = _open_scan(path)
    except OSError as exc:
        return {"status": "blocked", "reason": f"sumstats could not be read: {exc}", "chroms": []}
    chroms: set[str] = set()
    rows = 0
    header: list[str] | None = None
    chrom_index: int | None = None
    try:
        with handle as fh:
            for line in fh:
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                parts = line.rstrip("\n\r").split("\t")
                if header is None:
                    header = parts
                    chosen = _chrom_column(header)
                    if chosen == "ambiguous":
                        return {
                            "status": "blocked",
                            "reason": "sumstats has more than one chromosome column; no column was chosen",
                            "chroms": [],
                        }
                    if not isinstance(chosen, int):
                        return {
                            "status": "blocked",
                            "reason": "sumstats chromosome column was not found; no column index was guessed",
                            "chroms": [],
                        }
                    chrom_index = chosen
                    continue
                rows += 1
                if chrom_index >= len(parts) or not parts[chrom_index].strip():
                    return {
                        "status": "blocked",
                        "reason": f"sumstats data row {rows} has no chromosome value",
                        "chroms": [],
                    }
                chroms.add(parts[chrom_index].strip())
    except (OSError, UnicodeError, EOFError, ValueError) as exc:
        return {"status": "blocked", "reason": f"sumstats read failed: {exc}", "chroms": []}
    if header is None:
        return {"status": "blocked", "reason": "sumstats file has no header", "chroms": []}
    if rows == 0:
        return {"status": "blocked", "reason": "sumstats file has no data rows", "chroms": []}
    return {"status": "complete", "reason": "", "chroms": sorted(chroms), "rows": rows}


_A1_COLS = ("hm_effect_allele", "effect_allele", "a1", "allele1", "alt")
_A2_COLS = ("hm_other_allele", "other_allele", "a2", "allele0", "allele2", "ref")


def _header_has_alleles(path: str) -> bool:
    """Both an effect allele and the other allele must still be in the file."""
    try:
        with _open_text(path) as fh:
            header = fh.readline().rstrip("\n").split("\t")
    except OSError:
        return False
    folded = {name.strip().lower() for name in header}
    return bool(folded & set(_A1_COLS)) and bool(folded & set(_A2_COLS))


_CHROM_COLS = ("hm_chrom", "chromosome", "chrom", "chr", "CHR", "CHROM", "Chromosome")
_POS_COLS = ("hm_pos", "base_pair_location", "bp", "pos", "POS", "position", "Position")
_SNP_COLS = ("hm_rsid", "rsid", "SNP", "ID", "snp", "variant_id")


def _sample_sumstats(path: str) -> tuple[str, str, str, list[tuple[str, str, int]]]:
    samples: list[tuple[str, str, int]] = []
    with _open_text(path) as fh:
        header = fh.readline().rstrip("\n").split("\t")
        if not header:
            return "", "", "", []
        lower = {name: name for name in header}
        chrom_col = next((lower[c] for c in _CHROM_COLS if c in lower), "")
        pos_col = next((lower[c] for c in _POS_COLS if c in lower), "")
        snp_col = next((lower[c] for c in _SNP_COLS if c in lower), "")
        if not (chrom_col and pos_col and snp_col):
            return chrom_col, pos_col, snp_col, []
        ic, ip, ir = header.index(chrom_col), header.index(pos_col), header.index(snp_col)
        for i, line in enumerate(fh):
            if i >= 5000 or len(samples) >= 40:
                break
            parts = line.rstrip("\n").split("\t")
            if max(ic, ip, ir) >= len(parts):
                continue
            rsid = parts[ir].strip()
            if not rsid.startswith("rs"):
                continue
            try:
                pos = int(float(parts[ip]))
            except ValueError:
                continue
            samples.append((rsid, parts[ic].strip(), pos))
    return chrom_col, pos_col, snp_col, samples


def _bim_positions(template: str, samples: list[tuple[str, str, int]]) -> dict[str, int]:
    by_chrom: dict[str, set[str]] = {}
    for rsid, chrom, _pos in samples:
        by_chrom.setdefault(chrom_key(chrom), set()).add(rsid)
    found: dict[str, int] = {}
    for chrom, rsids in by_chrom.items():
        if not chrom.isdigit():
            continue
        bim = template.replace("{chr}", chrom)
        if not bim.endswith(".bim"):
            bim += ".bim"
        path = Path(bim)
        if not path.is_file():
            continue
        with path.open(encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 4 and parts[1] in rsids:
                    try:
                        found[parts[1]] = int(parts[3])
                    except ValueError:
                        continue
                    if rsids <= set(found):
                        break
    return found


def _rewrite_one(src: Path, dest: Path, use_chr: bool) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with _open_text(str(src)) as inp, dest.open("w", encoding="utf-8") as out:
        for line in inp:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                out.write(line if line.endswith("\n") else line + "\n")
                continue
            parts = line.rstrip("\n").split("\t")
            parts[0] = rewrite_chrom(parts[0], use_chr)
            out.write("\t".join(parts) + "\n")


def rewrite_beds(rewrites: list[dict[str, Any]]) -> None:
    for item in rewrites:
        use_chr = item.get("style") == "chr"
        if item.get("is_dir"):
            dest_dir = Path(item["dest"])
            for bed in _beds_in(item["src"]):
                _rewrite_one(Path(bed), dest_dir / Path(bed).name, use_chr)
        else:
            _rewrite_one(Path(item["src"]), Path(item["dest"]), use_chr)


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Probe enrichment inputs against a genome")
    parser.add_argument("--fai", default="")
    parser.add_argument("--chrom-sizes", default="")
    parser.add_argument("--chain", default="")
    parser.add_argument("--bim-template", default="")
    parser.add_argument("--bed", action="append", default=[])
    parser.add_argument("--bed-dir", action="append", default=[])
    parser.add_argument("--sumstats", action="append", default=[])
    parser.add_argument("--rewrite-json", default="", help="JSON list of {src,dest,style}")
    args = parser.parse_args()
    if args.rewrite_json:
        rewrite_beds(json.loads(args.rewrite_json))
        print(json.dumps({"rewritten": len(json.loads(args.rewrite_json))}))
        return 0
    print(json.dumps(collect_facts(args)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
