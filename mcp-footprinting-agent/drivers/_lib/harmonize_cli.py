"""Cluster entry for the progress driver. It uses the same adapter as local prepare."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from chromosome_format_adapter import adapt_chromosome_inputs, file_kind  # noqa: E402

_SUPPORTED = {"bed", "narrowpeak", "bedpe", "fragments"}
_PATH = re.compile(r"/[^\s\"']+")


def _catalog(request: dict) -> tuple[dict[str, int], str]:
    from chromosome_compatibility import read_chrom_sizes, read_fasta_fai

    fai = str(request.get("fai") or "")
    sizes = str(request.get("chrom_sizes") or "")
    fasta = str(request.get("fasta") or "")
    if fai and Path(fai).is_file():
        return read_fasta_fai(fai), fai
    if fasta and Path(fasta + ".fai").is_file():
        return read_fasta_fai(fasta), fasta + ".fai"
    if sizes and Path(sizes).is_file():
        return read_chrom_sizes(sizes), sizes
    return {}, ""


def _interval_paths(script: str) -> list[str]:
    found: list[str] = []
    for match in _PATH.findall(script):
        kind = file_kind(match)
        if kind in _SUPPORTED and Path(match).is_file() and match not in found:
            found.append(match)
    return found


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--script", required=True)
    parser.add_argument("--request", required=True)
    args = parser.parse_args(argv)
    request = json.loads(Path(args.request).read_text(encoding="utf-8"))
    script_path = Path(args.script)
    text = script_path.read_text(encoding="utf-8")
    catalog, identity = _catalog(request)
    paths = _interval_paths(text)
    if request.get("require_interval") and not paths:
        sys.stderr.write("caller script has no readable interval file to adapt\n")
        return 1
    if paths and not catalog:
        sys.stderr.write("reference catalog is not readable, so chromosome names were not adapted\n")
        return 1
    outputs: dict[str, str] = {}
    records = []
    work = str(request.get("work_dir") or script_path.parent)
    for index, source in enumerate(paths):
        label = f"interval_{index}"
        result = adapt_chromosome_inputs(
            task_id=str(request.get("task_id") or "progress"),
            executor_id=str(request.get("executor_id") or "local"),
            reference_identity=identity,
            catalog=catalog,
            genome=request.get("genome"),
            inputs={label: source},
            caller=request.get("caller"),
            caller_naming="reference",
            work_dir=work,
        )
        if result.get("status") == "BLOCKED":
            sys.stderr.write(str(result.get("reason") or "chromosome format adaptation failed") + "\n")
            return 1
        new = str(result.get("outputs", {}).get(label) or source)
        if new != source:
            if source not in text:
                sys.stderr.write("adapted file could not be substituted into the caller script\n")
                return 1
            text = text.replace(source, new)
        outputs[label] = new
        records.extend(result.get("records") or [])
    if text != script_path.read_text(encoding="utf-8"):
        script_path.write_text(text, encoding="utf-8")
    gate = script_path.with_suffix(".chromosome_gate.json")
    gate.write_text(json.dumps({
        "status": "adapted" if records else "unchanged",
        "outputs": outputs,
        "records": records,
        "executor_id": request.get("executor_id"),
        "reference_identity": identity,
    }, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
