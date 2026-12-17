#!/usr/bin/env bash
# Wellington driver — faithful port of the validated HPC pipeline, restructured to
# run INSIDE wellington.sif as one entrypoint (bash only).
#
# Ports:
#   pipelines/wellington/pipeline.py            BED3 prep -> wellington_footprints.py
#   pipelines/wellington_benchmark/wellington_bed.py   pick best FDR BED -> footprints.bed
#
# wellington_footprints.py is provided by pyDNase inside the image.
#
# Registry command:
#   bash {drivers}/wellington/run_wellington.sh --bam {bam} --peaks {peaks} \
#        --outdir {outdir} --threads {threads}
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/_lib/pick_file.sh"
source "$HERE/../_lib/resolve_inputs.sh"
source "$HERE/../_lib/py.sh"
MCP_PY="$(_mcp_py)" || exit 3

# Defaults match config.global.toml [tools.wellington] and pyDNase:
#   -fp 11,26,2  (widths 11–25 step 2)  -sh 35,36,1  (shoulder 35)
# prepare_run writes method_config.env so a confirmed user edit overrides these.
BAM=""; PEAKS=""; OUTDIR=""; THREADS=8; FDR="0.01"; FP="11,26,2"; SH="35,36,1"
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --fdr) FDR="$2"; shift 2;;
    --fp) FP="$2"; shift 2;;
    --sh) SH="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$PEAKS" ] && [ -n "$OUTDIR" ] || { echo "usage: --bam --peaks --outdir required" >&2; exit 2; }
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
mkdir -p "$OUTDIR"
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"

# --- assay: consume the BAM published by the assay-shift prep step ---
# pyDNase/Wellington has no assay switch and reads 5' ends straight off the alignments, so the
# correction has to happen before it runs: drivers/_lib/run_assay_shift_bam.sh
# writes assay_bam.path pointing at the original BAM for DNase-seq and at a
# Tn5-corrected copy for ATAC/scATAC/deaminase (see drivers/_lib/assay.sh).
ASSAY_PTR="$OUTDIR/assay_bam.path"
if [ -s "$ASSAY_PTR" ]; then
  BAM="$(head -1 "$ASSAY_PTR")"
  [ -s "$BAM" ] || { echo "assay_bam.path points at a missing BAM: $BAM" >&2; exit 3; }
  echo "[wellington] reading the assay-normalized BAM: $BAM"
else
  echo "[wellington] ERROR: assay_bam.path is missing. DNASE was not assumed." >&2
  exit 2
fi

# --- prep: BED3 with pyDNase minimum span (pipeline wellington/regions.py) ---
BED3="$OUTDIR/regions.bed6"
"$MCP_PY" "$HERE/regions.py" --peaks "$PEAKS" --out "$BED3" --fp "$FP" --sh "$SH"

# --- prep: ensure BAM index (pyDNase needs random access) ---
if [ ! -f "${BAM}.bai" ] && [ ! -f "${BAM%.*}.bai" ]; then
  if command -v samtools >/dev/null 2>&1; then
    echo "[wellington] indexing BAM"; samtools index "$BAM"
  else
    echo "[wellington] WARNING: BAM not indexed and samtools absent in image — pre-index the BAM" >&2
  fi
fi

# --- wellington: requires an empty output dir ---
WRUN="$OUTDIR/wellington_run"
rm -rf "$WRUN"; mkdir -p "$WRUN"
echo "[wellington] wellington_footprints.py (fdr=$FDR fp=$FP sh=$SH)"
( cd "$WRUN" && wellington_footprints.py "$BED3" "$BAM" "$WRUN" \
    -fdr "$FDR" -fp "$FP" -sh "$SH" -p "$THREADS" )

# --- assemble footprints.bed: largest non-empty *WellingtonFootprints.FDR*.bed ---
# Pipeline: never fall back to p-value cutoff BEDs when every FDR bed is empty.
OUT_BED="$OUTDIR/footprints.bed"
SEL=$(pick_largest "$WRUN" '*WellingtonFootprints.FDR*.bed')
if [ -z "$SEL" ]; then
  echo "[wellington] no non-empty FDR BED — writing empty footprints.bed (no p-value cutoff fallback)" >&2
  : > "$OUT_BED"
else
  cp "$SEL" "$OUT_BED"
fi
echo "[wellington] done: $(wc -l < "$OUT_BED" | tr -d ' ') footprints -> $OUT_BED"
