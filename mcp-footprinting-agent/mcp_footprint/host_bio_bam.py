"""Read one local BAM with the host-bio interpreter.

This module imports pysam and nothing from the MCP server. The core
interpreter starts it as a subprocess and passes the paths on stdin.
"""

from __future__ import annotations

import json
import sys


def _emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, separators=(",", ":")))
    sys.stdout.write("\n")


def probe(bam: str, index: str) -> dict:
    import pysam

    with pysam.AlignmentFile(bam, "rb", check_sq=False) as handle:
        n_records = sum(1 for _ in handle.fetch(until_eof=True))
        header = handle.header.to_dict()
    with pysam.AlignmentFile(bam, "rb", index_filename=index) as handle:
        indexed = sum(int(row.total) for row in handle.get_index_statistics())
    sequences = []
    for item in list(header.get("SQ") or []):
        sequences.append({"SN": item.get("SN"), "LN": item.get("LN")})
    order = str((header.get("HD") or {}).get("SO") or "")
    return {
        "ok": True,
        "n_records": n_records,
        "indexed": indexed,
        "sort_order": order,
        "sequences": sequences,
    }


def main() -> int:
    try:
        request = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        _emit({"ok": False, "kind": "input", "message": "probe input is not JSON"})
        return 2
    if not isinstance(request, dict):
        _emit({"ok": False, "kind": "input", "message": "probe input is not an object"})
        return 2
    bam = request.get("bam")
    index = request.get("index")
    if not isinstance(bam, str) or not isinstance(index, str) or not bam or not index:
        _emit({"ok": False, "kind": "input", "message": "bam and index are required"})
        return 2
    try:
        import pysam  # noqa: F401
    except ImportError as exc:
        _emit({"ok": False, "kind": "import", "message": str(exc)})
        return 3
    try:
        _emit(probe(bam, index))
    except (OSError, ValueError) as exc:
        _emit({
            "ok": False,
            "kind": "read",
            "error_type": type(exc).__name__,
            "message": str(exc),
        })
        return 4
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
