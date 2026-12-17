#!/usr/bin/env bash
# Lift scATAC fragment intervals (BED or 10x tsv) from hg19 → hg38 for pseudo-bulk prep.
#
# Registry:
#   bash {drivers}/scatac/run_liftover_fragments.sh \
#        --fragments {fragments} --chain {liftover_chain} --outdir {outdir} \
#        --sample {sample} --publish {publish_fragments}
set -euo pipefail

FRAGMENTS=""; CHAIN=""; OUTDIR=""; SAMPLE="scatac"; PUBLISH=""
while [ $# -gt 0 ]; do
  case "$1" in
    --fragments) FRAGMENTS="$2"; shift 2;; --chain) CHAIN="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;; --sample) SAMPLE="$2"; shift 2;;
    --publish) PUBLISH="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$FRAGMENTS" ] && [ -n "$CHAIN" ] && [ -n "$OUTDIR" ] || {
  echo "usage: --fragments --chain --outdir required" >&2; exit 2; }
case "${PUBLISH}" in "{"*) PUBLISH="";; esac

command -v liftOver >/dev/null 2>&1 || {
  echo "[liftover_fragments] liftOver required (biotools image)" >&2; exit 3; }
[ -f "$FRAGMENTS" ] || { echo "[liftover_fragments] missing fragments: $FRAGMENTS" >&2; exit 4; }
[ -f "$CHAIN" ] || { echo "[liftover_fragments] missing chain: $CHAIN" >&2; exit 4; }

mkdir -p "$OUTDIR"
WORK="$OUTDIR/_liftover_work"
mkdir -p "$WORK"
IN_BED="$WORK/in.bed"
LIFTED="$WORK/lifted.bed"
UNMAP="$WORK/unmapped.bed"
OUT_GZ="$OUTDIR/fragments.hg38.tsv.gz"

python3 - "$FRAGMENTS" "$IN_BED" <<'PY'
import gzip, sys
from pathlib import Path

src, dest = Path(sys.argv[1]), Path(sys.argv[2])

def open_text(p: Path):
    if str(p).endswith(".gz"):
        return gzip.open(p, "rt", encoding="utf-8", errors="replace")
    return p.open("rt", encoding="utf-8", errors="replace")

with open_text(src) as fin, dest.open("w", encoding="utf-8") as fout:
    for line in fin:
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 4:
            continue
        chrom, start, end, bc = parts[0], parts[1], parts[2], parts[3]
        if not chrom.startswith("chr"):
            chrom = "chr" + chrom
        fout.write(f"{chrom}\t{start}\t{end}\t{bc}\n")
PY

liftOver "$IN_BED" "$CHAIN" "$LIFTED" "$UNMAP"

python3 - "$LIFTED" "$OUT_GZ" <<'PY'
import gzip, sys
from pathlib import Path

src, dest = Path(sys.argv[1]), Path(sys.argv[2])
with src.open("rt", encoding="utf-8", errors="replace") as fin, \
     gzip.open(dest, "wt", encoding="utf-8") as fout:
    for line in fin:
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 4:
            continue
        chrom, start, end, bc = parts[0], parts[1], parts[2], parts[3]
        fout.write(f"{chrom}\t{start}\t{end}\t{bc}\t1\n")
PY

if [ -n "$PUBLISH" ]; then
  mkdir -p "$(dirname "$PUBLISH")"
  cp -f "$OUT_GZ" "$PUBLISH"
fi

python3 - "$OUTDIR/summary.json" "$SAMPLE" "$FRAGMENTS" "$OUT_GZ" "$PUBLISH" <<'PY'
import json, sys
from pathlib import Path

out = Path(sys.argv[1])
sample, src, lifted, publish = sys.argv[2:6]
payload = {
    "sample": sample,
    "source_fragments": src,
    "fragments_hg38": lifted,
    "published": publish or None,
}
out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
PY

echo "[liftover_fragments] wrote $OUT_GZ"
