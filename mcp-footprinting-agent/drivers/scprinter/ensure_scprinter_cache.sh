#!/usr/bin/env bash
# Fill the scPrinter reference cache when its files are missing.
# Genome FASTA is gzipped from the shared reference. GFF3 and the bias model
# are downloaded. Model weights are copied from the scPrinter install.
# A complete cache is left unchanged.
set -euo pipefail

CACHE=""; GENOME=""; FETCH=1
GFF_URL="https://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_41/gencode.v41.annotation.gff3.gz"
BIAS_URL="https://zenodo.org/record/15224770/files/hg38_bias_v2.h5"
while [ $# -gt 0 ]; do
  case "$1" in
    --cache) CACHE="$2"; shift 2;;
    --genome) GENOME="$2"; shift 2;;
    --fetch) FETCH="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
case "$CACHE" in ""|"{"*) echo "[scprinter-cache] --cache is required" >&2; exit 2;; esac
case "$FETCH" in ""|"{"*|1|true|TRUE|yes) FETCH=1;; *) FETCH=0;; esac
mkdir -p "$CACHE"

REQUIRED=(
  TFBS_model_py.pt
  nucleosome_model_py.pt
  dispersion_model_py.h5
  hg38_bias_v2.h5
  gencode_v41_GRCh38.fa.gz
  gencode_v41_GRCh38.gff3.gz
)
missing=0
for name in "${REQUIRED[@]}"; do
  [ -e "$CACHE/$name" ] || missing=1
done
if [ "$missing" = 0 ]; then
  echo "[scprinter-cache] complete ($CACHE); not regenerating"
  exit 0
fi

if [ ! -e "$CACHE/gencode_v41_GRCh38.fa.gz" ]; then
  case "$GENOME" in ""|"{"*) echo "[scprinter-cache] --genome is required to build the FASTA" >&2; exit 2;; esac
  [ -s "$GENOME" ] || { echo "[scprinter-cache] genome FASTA missing: $GENOME" >&2; exit 3; }
  if gzip -t "$GENOME" 2>/dev/null; then
    ln -sfn "$(realpath "$GENOME")" "$CACHE/gencode_v41_GRCh38.fa.gz"
  else
    gzip -c "$GENOME" > "$CACHE/gencode_v41_GRCh38.fa.gz.tmp"
    mv "$CACHE/gencode_v41_GRCh38.fa.gz.tmp" "$CACHE/gencode_v41_GRCh38.fa.gz"
  fi
  ln -sfn gencode_v41_GRCh38.fa.gz "$CACHE/GRCh38.primary_assembly.genome.fa.gz"
  echo "[scprinter-cache] FASTA -> $CACHE/gencode_v41_GRCh38.fa.gz"
fi

fetch() {
  local url="$1" dest="$2"
  if [ -e "$dest" ]; then
    return 0
  fi
  if [ "$FETCH" != 1 ]; then
    echo "[scprinter-cache] missing $dest and fetch is off" >&2
    return 3
  fi
  echo "[scprinter-cache] downloading $url"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL -o "$dest.tmp" "$url"
  elif command -v wget >/dev/null 2>&1; then
    wget -O "$dest.tmp" "$url"
  else
    echo "[scprinter-cache] need curl or wget to download $url" >&2
    return 3
  fi
  mv "$dest.tmp" "$dest"
}

fetch "$GFF_URL" "$CACHE/gencode_v41_GRCh38.gff3.gz"
fetch "$BIAS_URL" "$CACHE/hg38_bias_v2.h5"

CACHE="$CACHE" python3 - <<'PY'
import os
import shutil
from pathlib import Path

cache = Path(os.environ["CACHE"])
names = ("TFBS_model_py.pt", "nucleosome_model_py.pt", "dispersion_model_py.h5")
roots = []
try:
    import scprinter
    roots.append(Path(scprinter.__file__).resolve().parent)
except Exception:
    pass
for name in names:
    dest = cache / name
    if dest.exists():
        continue
    found = None
    for root in roots:
        for path in root.rglob(name):
            if path.is_file():
                found = path
                break
        if found:
            break
    if found is None:
        raise SystemExit(f"[scprinter-cache] {name} is not in the cache or the scPrinter install")
    os.symlink(found.resolve(), dest)
    print(f"[scprinter-cache] linked {name}")
PY

echo "[scprinter-cache] ready: $CACHE"
