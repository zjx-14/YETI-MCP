#!/usr/bin/env bash
# CENTIPEDE driver — faithful port of the validated HPC pipeline, restructured to run
# INSIDE centipede.sif as one entrypoint.
#
# Ports pipelines/centipede/pipeline.py (BAM index -> peaks BED3 -> MEME prep ->
# getfasta -> FIMO -> centipede_cli.R) + centipede_bed.py (sites.tsv -> footprints.bed).
# centipede_cli.R keeps the pipeline fit, read_cut_position, and inferred-core
# sites.tsv (core_width). The optional paper prior stays off, matching use_prior=false.
#
# Needs in image: samtools, bedtools, fimo (MEME suite), Rscript + CENTIPEDE R pkg.
#
# Registry command:
#   bash {drivers}/centipede/run_centipede.sh --bam {bam} --peaks {peaks} --motifs {motif_db} \
#        --ref-fasta {genome_fasta} --outdir {outdir} --threads {threads}
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/py.sh"
source "$HERE/../_lib/assay.sh"
MCP_PY="$(_mcp_py)" || exit 3
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; MOTIFS=""; FASTA=""; OUTDIR=""; THREADS=4; PVALUE="0.0001"; FLANK=100; MODE="all"; ASSAY=""; PRE_SHIFTED=""; MAX_MOTIFS=0
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --motifs) MOTIFS="$2"; shift 2;;
    --ref-fasta) FASTA="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --fimo-pvalue) PVALUE="$2"; shift 2;;
    --flank) FLANK="$2"; shift 2;;
    --mode) MODE="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;; --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    --max-motifs) MAX_MOTIFS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
# --pre-shifted: the reads were already Tn5-corrected upstream, so this driver
# must not shift them again (+8). See assay_resolve in drivers/_lib/assay.sh.
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
for req in BAM PEAKS MOTIFS FASTA OUTDIR; do
  [ -n "${!req}" ] || { echo "missing --$(echo "$req" | tr '[:upper:]' '[:lower:]' | tr '_' '-')" >&2; exit 2; }
done
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
# Unset {max_motifs} placeholder must not abort under set -e.
case "$MAX_MOTIFS" in ""|"{"*) MAX_MOTIFS=0;; esac
# prepare_run writes tf_scope.json with max_motifs even when the registry
# command template (live MCP process) has not yet picked up --max-motifs.
if [ "$MAX_MOTIFS" -eq 0 ] 2>/dev/null && [ -f "$OUTDIR/tf_scope.json" ]; then
  MAX_FROM_SCOPE=$("$MCP_PY" -c "import json; d=json.load(open('$OUTDIR/tf_scope.json')); print(int(d.get('max_motifs') or 0))" 2>/dev/null || echo 0)
  case "$MAX_FROM_SCOPE" in ""|*[!0-9]*) MAX_FROM_SCOPE=0;; esac
  if [ "$MAX_FROM_SCOPE" -gt 0 ]; then
    MAX_MOTIFS="$MAX_FROM_SCOPE"
    echo "[centipede] max_motifs=$MAX_MOTIFS from tf_scope.json"
  fi
fi
WORK="$OUTDIR/centipede_work"; mkdir -p "$WORK"

# --- step 1: BAM index ---
[ -f "${BAM}.bai" ] || samtools index "$BAM"

# --- step 2: peaks -> sorted BED3 ---
PK="$PEAKS"; [ "${PK##*.}" = "gz" ] && { gunzip -c "$PK" > "$WORK/peaks_raw"; PK="$WORK/peaks_raw"; }
grep -vE '^(#|track|browser)' "$PK" | cut -f1-3 > "$WORK/peaks_unsorted.bed"
[ -s "$WORK/peaks_unsorted.bed" ] || { echo "no valid BED rows in $PEAKS" >&2; exit 1; }
bedtools sort -i "$WORK/peaks_unsorted.bed" > "$WORK/peaks_filt.bed"

# --- step 3: MEME motif file (use MEME/JASPAR directly; count MOTIF entries) ---
MEME="$WORK/motif_for_fimo.meme"
if grep -qiE '^MEME version' "$MOTIFS" || grep -q $'\nMOTIF ' "$MOTIFS" || head -1 "$MOTIFS" | grep -q '^MOTIF '; then
  if [ "$MAX_MOTIFS" -gt 0 ] 2>/dev/null; then
    "$MCP_PY" - "$MOTIFS" "$MEME" "$MAX_MOTIFS" <<'PY'
import sys
from pathlib import Path
src, dst, n = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3])
text = src.read_text(encoding="utf-8", errors="replace")
lines = text.splitlines(keepends=True)
out, kept, total = [], 0, 0
in_motif = False
for line in lines:
    if line.startswith("MOTIF "):
        total += 1
        if kept >= n:
            in_motif = False
            continue
        kept += 1
        in_motif = True
        out.append(line)
        continue
    if kept == 0 or in_motif:
        out.append(line)
dst.write_text("".join(out), encoding="utf-8")
print(f"[centipede] max_motifs={n}: kept {kept}/{total} MOTIF entries -> {dst}", flush=True)
if kept < 1:
    raise SystemExit("max_motifs filter kept zero motifs")
PY
  else
    ln -sf "$(readlink -f "$MOTIFS")" "$MEME"
  fi
else
  echo "centipede: motif file is not MEME/JASPAR format ($MOTIFS)" >&2; exit 1
fi

# --- step 4: getfasta (ensure a writable .fai) ---
REF="$FASTA"
if [ ! -f "${FASTA}.fai" ]; then
  cp -a "$FASTA" "$WORK/genome_reference.fa" 2>/dev/null || ln -sf "$(readlink -f "$FASTA")" "$WORK/genome_reference.fa"
  REF="$WORK/genome_reference.fa"; samtools faidx "$REF"
fi
bedtools getfasta -fi "$REF" -bed "$WORK/peaks_filt.bed" -fo "$WORK/peaks_filt.fa"
[ -s "$WORK/peaks_filt.fa" ] || { echo "empty peak FASTA" >&2; exit 1; }

# --- step 5: FIMO ---
fimo --text --parse-genomic-coord "$MEME" "$WORK/peaks_filt.fa" | gzip -c > "$WORK/fimo.txt.gz"
[ -s "$WORK/fimo.txt.gz" ] || { echo "FIMO produced no output" >&2; exit 1; }

# --- step 6: CENTIPEDE R ---
OUT_PREFIX="$OUTDIR/$(basename "${BAM%.bam}")"
# CENTIPEDE models DNase-style cut profiles; {assay} switches the cut site onto the
# Tn5 insertion centre for ATAC/scATAC/deaminase (see drivers/_lib/assay.sh).
assay_report centipede "$ASSAY" "DNase-seq"
echo "[centipede] Rscript centipede_cli.R (mode=$MODE, assay=$(assay_norm "$ASSAY"))"
Rscript "$HERE/centipede_cli.R" "$BAM" "$WORK/fimo.txt.gz" "$OUT_PREFIX" "$PVALUE" "$FLANK" "$MODE" "$ASSAY"

# --- step 7: assemble footprints.bed from *_sites.tsv ---
"$MCP_PY" "$HERE/centipede_sites_to_bed.py" "$OUTDIR" "$OUTDIR/footprints.bed" 0.5 "$FLANK"
echo "[centipede] done -> $OUTDIR/footprints.bed"
