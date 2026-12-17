"""K562/GM12878 TF lists and JASPAR MA allowlists (pipeline chip_motif parity).

Single source of truth when the benchmark pipeline checkout is present:
``benchmark/pipeline/pipelines/motif_lists/``. Bundled copies under
``data/tf_lists`` and ``data/motif_lists`` are used when the pipeline tree
is absent (standalone MCP deploy).
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
_BENCHMARK_ROOT = REPO_ROOT.parent.parent  # …/benchmark
_PIPELINE_MOTIF_LISTS = _BENCHMARK_ROOT / "pipeline" / "pipelines" / "motif_lists"

_CELL_FILES = {
    "K562": {
        "tf_list": ("tf_list.chip_k562.txt", "data/tf_lists/chip_k562.txt"),
        "motif_accessions": (
            "motif_accessions.chip_k562.txt",
            "data/motif_lists/motif_accessions.chip_k562.txt",
        ),
    },
    "GM12878": {
        "tf_list": ("tf_list.chip_gm12878.txt", "data/tf_lists/chip_gm12878.txt"),
        "motif_accessions": (
            "motif_accessions.chip_gm12878.txt",
            "data/motif_lists/motif_accessions.chip_gm12878.txt",
        ),
    },
}


def normalize_cell_line(cell_line: str | None) -> str:
    raw = str(cell_line or "").strip().upper()
    if not raw:
        return ""
    if raw.startswith("K562"):
        return "K562"
    if raw.startswith("GM12878"):
        return "GM12878"
    return raw.split("_")[0] if raw else ""


def _resolve_bundled(cell: str, kind: str) -> Path | None:
    spec = _CELL_FILES.get(cell, {}).get(kind)
    if not spec:
        return None
    pipeline_name, bundled_rel = spec
    pipeline_path = _PIPELINE_MOTIF_LISTS / pipeline_name
    bundled_path = (REPO_ROOT / bundled_rel).resolve()
    if pipeline_path.is_file():
        return pipeline_path.resolve()
    if bundled_path.is_file():
        return bundled_path
    return None


def resolve_chip_tf_list_path(cell_line: str | None) -> Path | None:
    cell = normalize_cell_line(cell_line)
    if not cell:
        return None
    return _resolve_bundled(cell, "tf_list")


def resolve_motif_accessions_path(cell_line: str | None) -> Path | None:
    cell = normalize_cell_line(cell_line)
    if not cell:
        return None
    return _resolve_bundled(cell, "motif_accessions")


def load_motif_accession_allowlist(path: str | Path | None) -> set[str]:
    """MA accession tokens (e.g. MA0139.1), uppercased."""
    if not path:
        return set()
    p = Path(path)
    if not p.is_file():
        return set()
    out: set[str] = set()
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip().split("#", 1)[0].strip()
        if not s or s.lower().startswith("accession"):
            continue
        out.add(s.upper())
    return out


def cell_line_maps_from_config(
    references: dict,
    repo_root: Path,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build tf_list and motif_accessions path maps (config overrides bundled)."""

    def _map_key(raw: dict, *, kind: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for key, val in (raw or {}).items():
            if isinstance(val, dict):
                path = str(val.get("path") or "")
            else:
                path = str(val or "")
            k = str(key)
            p: Path | None = None
            if path:
                p = Path(path)
                if not p.is_absolute():
                    p = (repo_root / path).resolve()
                if not p.is_file():
                    p = None
            if p is None:
                p = (
                    resolve_chip_tf_list_path(k)
                    if kind == "tf_list"
                    else resolve_motif_accessions_path(k)
                )
            if not p or not p.is_file():
                continue
            out[k] = str(p)
            bare = k.split("_")[0]
            out.setdefault(bare, str(p))
            out.setdefault(bare.upper(), str(p))
        return out

    tf_map = _map_key(references.get("tf_list_by_cell_line") or {}, kind="tf_list")
    ma_map = _map_key(references.get("motif_accessions_by_cell_line") or {}, kind="motif_accessions")
    for cell in ("K562", "GM12878"):
        if cell not in tf_map:
            p = resolve_chip_tf_list_path(cell)
            if p:
                tf_map[cell] = str(p)
        if cell not in ma_map:
            p = resolve_motif_accessions_path(cell)
            if p:
                ma_map[cell] = str(p)
    return tf_map, ma_map
