#!/usr/bin/env bash
# PIQ driver — faithful port of the validated HPC pipeline, restructured to run
# INSIDE piq.sif as a single entrypoint (bash+awk only; the image is R-only).
#
# Ports:
#   pipelines/piq/pipeline.py   bam2rdata -> pwmmatch (per motif) -> pertf (per motif)
#   pipelines/piq/common.hg38.r runtime config (shipped alongside as common.hg38.r)
#   pipelines/piq_benchmark/piq_bed.py   calls/*-calls[.all].csv -> footprints.bed
#
# PIQ's own R scripts (bam2rdata.r, pwmmatch.exact.r, pertf.r, load_libraries.R)
# live in the image at --container-root (default /app/piq-single).
#
# Registry command:
#   bash {drivers}/piq/run_piq.sh --bam {bam} --jaspar-pfms {motif_db} \
#        --outdir {outdir} --threads {threads} --motif-parallel {threads} \
#        --container-root /app/piq-single --common-template {drivers}/piq/common.hg38.r
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../_lib/py.sh"
source "$HERE/../_lib/resolve_inputs.sh"
MCP_PY="$(_mcp_py)" || exit 3

BAM=""; JASPAR=""; OUTDIR=""; THREADS=8; MOTIF_PARALLEL=4; MAX_MOTIFS=0; TF_LIST=""
CROOT="/app/piq-single"; COMMON_TEMPLATE=""; AVOID_SEQBIAS="TRUE"; PURITY_MIN=0; PEAKS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --jaspar-pfms) JASPAR="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --motif-parallel) MOTIF_PARALLEL="$2"; shift 2;;
    --max-motifs) MAX_MOTIFS="$2"; shift 2;;
    --tf-list) TF_LIST="$2"; shift 2;;
    --container-root) CROOT="$2"; shift 2;;
    --common-template) COMMON_TEMPLATE="$2"; shift 2;;
    --avoid-seqbias) AVOID_SEQBIAS="$2"; shift 2;;
    --purity-min) PURITY_MIN="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

[ -n "$BAM" ] && [ -n "$JASPAR" ] && [ -n "$OUTDIR" ] || { echo "usage: --bam --jaspar-pfms --outdir required" >&2; exit 2; }
# An unset {max_motifs} arrives literally, and `[ "{max_motifs}" -gt 0 ]` is not a
# false comparison but a fatal one — "integer expression expected", which under
# `set -e` kills the run before PIQ starts. 0 means "all motifs".
case "$MAX_MOTIFS" in ""|"{"*) MAX_MOTIFS=0;; esac
case "$TF_LIST" in ""|"{"*) TF_LIST="";; esac
case "$PEAKS" in ""|"{"*) PEAKS="";; esac
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
# PIQ reads 5' ends as cut sites. The shift prep must name the BAM. A missing
# pointer is not a DNase library.
ASSAY_PTR="$OUTDIR/assay_bam.path"
if [ -s "$ASSAY_PTR" ]; then
  BAM="$(head -1 "$ASSAY_PTR")"
  [ -s "$BAM" ] || { echo "assay_bam.path points at a missing BAM: $BAM" >&2; exit 3; }
  echo "[piq] reading the assay-normalized BAM: $BAM"
else
  echo "[piq] ERROR: assay_bam.path is missing. DNASE was not assumed." >&2
  exit 2
fi
[ -f "$CROOT/load_libraries.R" ] || { echo "PIQ scripts not found at $CROOT — set --container-root to the in-image PIQ dir" >&2; exit 3; }
[ "$MOTIF_PARALLEL" -ge 1 ] || MOTIF_PARALLEL=1

WORK="$OUTDIR/work"; MATCH="$OUTDIR/motif_matches"; CALLS="$OUTDIR/calls"; TMP="$OUTDIR/tmp_pi"
mkdir -p "$WORK" "$MATCH" "$CALLS" "$TMP"

# Optional TF allow-list: rewrite JASPAR to only matching TF names (header field 2).
# JASPAR header form: >MA0004.1<tab>Arnt
if [ -n "$TF_LIST" ] && [ -f "$TF_LIST" ]; then
  SCOPED="$WORK/motifs_scoped.jaspar"
  "$MCP_PY" - "$JASPAR" "$TF_LIST" "$SCOPED" <<'PY'
import sys
jaspar, tf_list, out = sys.argv[1], sys.argv[2], sys.argv[3]
allow = set()
for line in open(tf_list, encoding="utf-8", errors="replace"):
    s = line.split("#", 1)[0].strip()
    if s:
        allow.add(s.split()[0].upper())
if not allow:
    raise SystemExit("tf-list is empty")
keep = False
n_keep = 0
with open(jaspar, encoding="utf-8", errors="replace") as fi, open(out, "w", encoding="utf-8") as fo:
    for line in fi:
        if line.startswith(">"):
            parts = line[1:].strip().split()
            name = parts[1] if len(parts) > 1 else parts[0]
            # strip versioned MA id-only headers
            keep = name.upper() in allow or (parts[0].upper() in allow)
            if keep:
                n_keep += 1
                fo.write(line)
        elif keep:
            fo.write(line)
print(f"[piq] tf-list filter: kept {n_keep} motifs -> {out}", flush=True)
if n_keep < 1:
    raise SystemExit("tf-list matched zero JASPAR motifs — check TF spelling vs JASPAR names")
PY
  JASPAR="$SCOPED"
fi

# --- render common.hg38.r (set avoid.seqbias for this run) ---
COMMON="$WORK/common.hg38.r"
SRC="${COMMON_TEMPLATE:-$CROOT/common.hg38.r}"
[ -f "$SRC" ] || { echo "common.hg38.r template not found: $SRC" >&2; exit 3; }
sed "s/^avoid\.seqbias *<-.*/avoid.seqbias <- $AVOID_SEQBIAS/" "$SRC" > "$COMMON"

# Threads per motif worker (avoid oversubscription), mirrors _motif_worker_threads().
PW=$(( THREADS / MOTIF_PARALLEL )); [ "$PW" -ge 1 ] || PW=1
export PIQ_THREADS="$PW"

# --- count motifs (JASPAR PFM: one '>' header per motif) ---
NMOTIFS=$(grep -c '^>' "$JASPAR" 2>/dev/null || echo 0)
[ "$NMOTIFS" -gt 0 ] || { echo "no motifs found in $JASPAR (expected JASPAR '>' headers)" >&2; exit 3; }
if [ "$MAX_MOTIFS" -gt 0 ] && [ "$MAX_MOTIFS" -lt "$NMOTIFS" ]; then NMOTIFS="$MAX_MOTIFS"; fi
echo "$NMOTIFS" > "$WORK/nmotifs.txt"
echo "[piq] $NMOTIFS motifs | parallel=$MOTIF_PARALLEL | PIQ_THREADS=$PIQ_THREADS"

cd "$CROOT"
export CROOT COMMON MATCH TMP CALLS JASPAR

# --- step 3: bam2rdata ---
BAMRDATA="$WORK/dnase_reads.RData"; export BAMRDATA
echo "[piq] bam2rdata"
Rscript "$CROOT/bam2rdata.r" "$COMMON" "$BAMRDATA" "$BAM"

# --- step 4: pwmmatch (parallel per motif) ---
echo "[piq] pwmmatch x$NMOTIFS"
run_pwmmatch() { Rscript "$CROOT/pwmmatch.exact.r" "$COMMON" "$JASPAR" "$1" "$MATCH/" || echo "pwmmatch motif $1 failed" >&2; }
export -f run_pwmmatch
seq 1 "$NMOTIFS" | xargs -P "$MOTIF_PARALLEL" -I{} bash -c 'run_pwmmatch "$@"' _ {}

# --- step 5: pertf (parallel per motif) ---
echo "[piq] pertf x$NMOTIFS"
run_pertf() {
  mkdir -p "$TMP/$1"
  Rscript "$CROOT/pertf.r" "$COMMON" "$MATCH/" "$TMP/$1/" "$CALLS/" "$BAMRDATA" "$1" \
    || echo "pertf motif $1 failed" >&2
}
export -f run_pertf
seq 1 "$NMOTIFS" | xargs -P "$MOTIF_PARALLEL" -I{} bash -c 'run_pertf "$@"' _ {}

# --- account for motifs that dropped out -----------------------------------
# Both parallel stages above end in `|| echo ... >&2`, so a motif that dies
# leaves xargs' exit status at 0 and the assembly step below simply uses
# whichever files exist. The run then reports "done: N footprints" with no hint
# that part of the work is missing.
#
# Measured: with 3 motifs and --motif-parallel 8, one motif failed in EVERY run
# and a DIFFERENT one each time — motif 1 under docker, motif 3 under apptainer —
# which is what concurrent pwmmatch workers each loading a ~3GB BSgenome look
# like when memory runs out. The two runs then reported 195,537 and 383,766
# footprints from nominally identical inputs, and neither said anything was
# wrong. At the full 1,019 motifs an unknown fraction would vanish the same way.
DONE_MATCH=$(ls "$MATCH"/*.pwmout.RData 2>/dev/null | wc -l | tr -d ' ')
MISSING=$(( NMOTIFS - DONE_MATCH ))
echo "$DONE_MATCH/$NMOTIFS" > "$WORK/motifs_completed.txt"
if [ "$MISSING" -gt 0 ]; then
  echo "[piq] WARNING: $MISSING of $NMOTIFS motif(s) produced no pwmmatch output." >&2
  echo "[piq] Missing indices:" >&2
  for i in $(seq 1 "$NMOTIFS"); do
    [ -f "$MATCH/$i.pwmout.RData" ] || echo "[piq]   motif $i" >&2
  done
  echo "[piq] footprints.bed below covers only the $DONE_MATCH that completed, so" >&2
  echo "[piq] the call count is NOT comparable with a full run. Each worker loads a" >&2
  echo "[piq] BSgenome; lower --motif-parallel if this is memory pressure." >&2
fi
if [ "$DONE_MATCH" -eq 0 ]; then
  echo "[piq] ERROR: every motif failed — refusing to write an empty result as success." >&2
  exit 3
fi

# --- step 6: assemble footprints.bed (port of piq_bed.py) ---
# Prefer *-calls.all.bed (motif span). Else *-calls.all.csv, else *-calls.csv.
# Skip reverse-complement files.
echo "[piq] assembling footprints.bed"
# PIQ names its outputs after the motif, and JASPAR names carry a space
# (">MA0139.1 CTCF" -> "1-MA01391 CTCF-calls.all.csv"). Collecting them into a
# word-split string and passing it unquoted to awk therefore breaks the path in
# half on every real JASPAR file. Read them null-delimited into an array.
collect_calls() {                     # $1 = -name glob
  local f
  while IFS= read -r -d '' f; do
    case "$f" in *.RC-*) continue;; esac
    FILES+=("$f")
  done < <(find "$CALLS" -maxdepth 1 -name "$1" -size +0c -print0 2>/dev/null)
}
FILES=()
collect_calls '*-calls.all.bed'
USE_BED=0
if [ ${#FILES[@]} -gt 0 ]; then
  USE_BED=1
else
  collect_calls '*-calls.all.csv'
  [ ${#FILES[@]} -gt 0 ] || collect_calls '*-calls.csv'
fi
OUT_BED="$OUTDIR/footprints.bed"
if [ ${#FILES[@]} -eq 0 ]; then
  echo "[piq] WARNING: no calls files produced — writing empty footprints.bed" >&2
  : > "$OUT_BED"
else
  # BED (bindcall.r): chr, 1-based coord, coord+motif_width, name, purity×1000, strand.
  # Stored as 0-based half-open [coord-1, coord+width-1).
  # CSV fallback: "","chr","coord","pwm","shape","score","purity" → 2 bp around coord.
  # Motif label comes from the filename so native import can map motif → TF.
  : > "$OUT_BED"
  for f in "${FILES[@]}"; do
    bn=$(basename "$f")
    motif="$bn"
    case "$bn" in
      *-calls.all.bed) motif="${bn%-calls.all.bed}";;
      *-calls.all.csv) motif="${bn%-calls.all.csv}";;
      *-calls.csv) motif="${bn%-calls.csv}";;
    esac
    # strip leading "<pwm_index>-"
    case "$motif" in
      [0-9]*-*) motif="${motif#*-}";;
    esac
    [ -n "$motif" ] || motif="."
    if [ "$USE_BED" -eq 1 ]; then
      awk -v pmin="$PURITY_MIN" -v motif="$motif" -F'\t' '
        $0 ~ /^track/ || $0 ~ /^#/ || NF < 3 { next }
        {
          start=$2+0; end=$3+0; pur=$5+0
          if (pur > 1) pur=pur/1000
          start=start-1; if (start<0) start=0; end=end-1
          if (end<=start || pur < pmin) next
          key=$1 SUBSEP start SUBSEP end
          if (!(key in best) || pur>best[key]) best[key]=pur
        }
        END {
          for (k in best) {
            split(k,a,SUBSEP)
            printf "%s\t%d\t%d\t%s\t%.6g\t.\n", a[1],a[2],a[3],motif,best[k]
          }
        }
      ' "$f" >> "$OUT_BED"
    else
      awk -v pmin="$PURITY_MIN" -v motif="$motif" -F',' '
        { for (i=1;i<=NF;i++) gsub(/^"|"$/, "", $i)
          if (NF < 7) next
          c=tolower($2); if (c=="row"||c=="id"||c=="chrom"||c=="chr"||c=="") next
          chrom=$2; if (chrom=="") next
          pos=int($3+0); pur=$7+0.0
          start=pos-1; if (start<0) start=0; end=pos+1
          if (pur < pmin) next
          key=chrom SUBSEP start SUBSEP end
          if (!(key in best) || pur>best[key]) best[key]=pur }
        END {
          for (k in best) {
            split(k,a,SUBSEP)
            printf "%s\t%d\t%d\t%s\t%.6g\t.\n", a[1],a[2],a[3],motif,best[k]
          }
        }
      ' "$f" >> "$OUT_BED"
    fi
  done
  sort -k1,1 -k2,2n -k3,3n -k4,4 -o "$OUT_BED" "$OUT_BED"
  if [ -n "$PEAKS" ] && [ -s "$PEAKS" ]; then
    "$MCP_PY" "$HERE/filter_peak_overlap.py" --bed "$OUT_BED" --peaks "$PEAKS"
  fi
fi

N=$(wc -l < "$OUT_BED" | tr -d ' ')
if [ "$N" -eq 0 ]; then
  # Distinguish empty PIQ science (purity filter) from a missing-assembly bug.
  ALL_N=$(find "$CALLS" -maxdepth 1 -name '*-calls.all.bed' ! -name '*.RC-*' -size +0c 2>/dev/null | wc -l | tr -d ' ')
  if [ "${ALL_N:-0}" -gt 0 ]; then
    MAXP=$("$MCP_PY" - "$CALLS" <<'PY' || true
import sys
from pathlib import Path
root = Path(sys.argv[1])
mx = 0.0
for bed in root.glob("*-calls.all.bed"):
    if ".RC-" in bed.name:
        continue
    for line in bed.open(encoding="utf-8", errors="replace"):
        if line.startswith(("track", "#")):
            continue
        parts = line.rstrip("\n").split("\t")
        if len(parts) < 5:
            continue
        try:
            pur = float(parts[4])
        except ValueError:
            continue
        if pur > 1:
            pur /= 1000.0
        if pur > mx:
            mx = pur
print(f"{mx:.4f}")
PY
)
    echo "[piq] ZERO footprints after purity_min=${PURITY_MIN} peak-overlap filter." >&2
    echo "[piq] ${ALL_N} *-calls.all.bed file(s) exist; max observed purity=${MAXP:-unknown}." >&2
    echo "[piq] This is an empty scientific result under the configured purity cut, not a missing-output parser bug." >&2
    echo "[piq] Re-run with cell-matched TFs (scope_mode=cell_chip) or a TF list known to bind in this sample." >&2
  fi
fi
echo "[piq] done: $N footprints -> $OUT_BED"
