#!/usr/bin/env bash
# Build <fimo-root>/<TF>/<accession>/fimo.tsv when that tree is missing.
# Uses the reference FASTA and a MEME motif file. An existing fimo.tsv is left as-is.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

FIMO_ROOT=""; GENOME=""; MOTIF=""; THRESH="1e-4"; OUTDIR=""
while [ $# -gt 0 ]; do
  case "$1" in
    --fimo-root) FIMO_ROOT="$2"; shift 2;;
    --genome) GENOME="$2"; shift 2;;
    --motif-db) MOTIF="$2"; shift 2;;
    --thresh) THRESH="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
case "$FIMO_ROOT" in ""|"{"*) echo "[fimo] --fimo-root is required" >&2; exit 2;; esac
mkdir -p "$FIMO_ROOT"

EXISTING="$(find "$FIMO_ROOT" \( -name fimo.tsv -o -name fimo.tsv.gz \) -print -quit || true)"
if [ -n "$EXISTING" ]; then
  echo "[fimo] tree already present ($EXISTING); not regenerating"
  exit 0
fi

case "$GENOME" in ""|"{"*) echo "[fimo] --genome is required to build a missing FIMO tree" >&2; exit 2;; esac
case "$MOTIF" in ""|"{"*) echo "[fimo] --motif-db is required to build a missing FIMO tree" >&2; exit 2;; esac
[ -s "$GENOME" ] || { echo "[fimo] genome FASTA missing: $GENOME" >&2; exit 3; }
[ -s "$MOTIF" ] || { echo "[fimo] motif file missing: $MOTIF" >&2; exit 3; }
command -v fimo >/dev/null 2>&1 || { echo "[fimo] fimo is not on PATH (need the biotools image)" >&2; exit 3; }

WORK="${OUTDIR:-$FIMO_ROOT/.scan}"
rm -rf "$WORK/fimo_out"
mkdir -p "$WORK"
echo "[fimo] scanning $GENOME with $MOTIF at thresh $THRESH"
fimo --thresh "$THRESH" --oc "$WORK/fimo_out" "$MOTIF" "$GENOME"
[ -s "$WORK/fimo_out/fimo.tsv" ] || { echo "[fimo] fimo wrote no fimo.tsv" >&2; exit 4; }
python3 "$HERE/split_fimo_tree.py" --fimo-tsv "$WORK/fimo_out/fimo.tsv" --motif-db "$MOTIF" --fimo-root "$FIMO_ROOT"
echo "[fimo] ready: $FIMO_ROOT"
