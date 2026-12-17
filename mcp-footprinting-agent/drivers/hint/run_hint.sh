#!/usr/bin/env bash
# HINT (RGT-HINT) driver — faithful port of the validated HPC pipeline, restructured
# to run INSIDE hint.sif as one entrypoint (bash only).
#
# Ports pipelines/hint/pipeline.py: paired-end detection, variant flags, rgt-hint
# footprinting, and canonical footprints.bed.
#
# Variants (via --assay / --bias-correction):
#   HINT       rgt-hint footprinting --dnase-seq
#   HINT_BC    rgt-hint footprinting --dnase-seq --bias-correction
#   HINT_ATAC  rgt-hint footprinting --atac-seq        <-- "hint-atac"
#
# rgt-hint + rgtdata are provided by the image / bind. NOTE: rgtdata must already
# contain the organism genome — compute nodes have no network, so setupGenomicData
# cannot run inside a HINT call. Bootstrap with ensure_hint_rgtdata (or must-prestage
# a complete tree) and pass --rgtdata / set references.rgtdata.
#
# Registry command:
#   bash {drivers}/hint/run_hint.sh --bam {bam} --peaks {peaks} --outdir {outdir} \
#        --assay {assay} --organism {genome} --threads {threads}
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/py.sh"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/pick_file.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; OUTDIR=""; ASSAY=""; BIAS=0; ORGANISM="hg38"; RGTDATA=""; THREADS=8; PRE_SHIFTED=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;;
    --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    --bias-correction) BIAS="$2"; shift 2;;
    --organism) ORGANISM="$2"; shift 2;;
    --rgtdata) RGTDATA="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$PEAKS" ] && [ -n "$OUTDIR" ] || { echo "usage: --bam --peaks --outdir required" >&2; exit 2; }
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
mkdir -p "$OUTDIR"
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
[ -n "$RGTDATA" ] && export RGTDATA="$RGTDATA"

assay_norm "$ASSAY" >/dev/null || {
  echo "[hint] ERROR: assay ${ASSAY:-<empty>} is unresolved. DNASE was not assumed." >&2
  exit 2
}
# Which rgt-hint mode to use. --atac-seq carries HINT's own Tn5 correction and
# the ATAC cleavage model. Cell Ranger coordinates are already +4/−5, so those
# BAMs are reverse-shifted first (pipeline skip_atac_tn5_shift) and still use
# --atac-seq. pre_shifted=0 is a raw BAM: no reverse-shift. 4/-4 is not the
# Cell Ranger convention this inversion undoes, so that still refuses.
# Deaminase libraries are Tn5-tagmented and go through the ATAC mode too.
bash "$HERE/unshift_cellranger_bam.sh" --bam "$BAM" --outdir "$OUTDIR" \
  --assay "$ASSAY" --pre-shifted "$PRE_SHIFTED" --threads "$THREADS" || exit $?
if [ -s "$OUTDIR/hint_bam.plan" ]; then
  BAM=$(sed -n '1p' "$OUTDIR/hint_bam.plan")
fi
# Conventions this reverse-shift does not cover (4/-4, deaminase +4/-5).
if [ -s "$OUTDIR/hint_bam.action" ] && [ "$(sed -n '1p' "$OUTDIR/hint_bam.action")" = SKIP ] \
   && assay_pre_shifted "$PRE_SHIFTED" && assay_is_tn5 "$ASSAY"; then
  assay_reject_pre_shifted hint "$ASSAY" "$PRE_SHIFTED" "--atac-seq" || exit 3
fi
A=$(assay_norm "$ASSAY")
case "$A" in DEAMINASE|SCATAC) A=ATAC;; esac

# PSEUDOCUTSITE needs its own branch, and used to have none — it fell through to
# the DNase arm below and HINT then applied a DNase I bias model to C->T edit
# positions, where that model means nothing. Neither of HINT's bias models
# applies here: an edit is not a nick and not a Tn5 insertion.
#
# --dnase-seq WITHOUT --bias-correction is the one mode that is correct, because
# it reduces to "count cuts at the 5' base" — and for a pseudo-cutsite record the
# coordinate already IS the signal. So force bias correction off rather than let
# a caller-supplied --bias-correction 1 silently reintroduce the wrong model.
if [ "$A" = PSEUDOCUTSITE ]; then
  A=DNASE
  if [ "$BIAS" != "0" ]; then
    echo "[hint] pseudo-cutsite input: forcing --bias-correction off. HINT's bias" >&2
    echo "[hint] models describe DNase I nicking and Tn5 insertion; neither" >&2
    echo "[hint] describes a C->T edit, so correcting by one would be worse than" >&2
    echo "[hint] not correcting at all." >&2
    BIAS=0
  fi
  echo "[hint] pseudo-cutsite: --dnase-seq with no bias correction (the record" >&2
  echo "[hint] coordinate is already the signal)." >&2
fi
assay_report hint "$ASSAY" "either mode"

# --- decompress peaks if gzipped ---
PK="$PEAKS"
if [ "${PK##*.}" = "gz" ]; then
  DEC="$OUTDIR/$(basename "${PK%.gz}")"
  gunzip -c "$PK" > "$DEC"; PK="$DEC"
fi

# --- paired-end detection (needs samtools; default 0 if absent) ---
PAIRED=0
if command -v samtools >/dev/null 2>&1; then
  PAIRED=$(samtools view -c -f 1 "$BAM" 2>/dev/null || echo 0)
  if [ ! -f "${BAM}.bai" ] && [ ! -f "${BAM%.*}.bai" ]; then samtools index "$BAM" || true; fi
fi

# --- output prefix (mirrors pipeline.py) ---
BASE=$(basename "$PK"); BASE="${BASE%.*}"
if [ "$A" = "ATAC" ]; then SUF="_HINT_ATAC";
elif [ "$BIAS" != "0" ]; then SUF="_HINT_BC";
else SUF="_HINT"; fi
[ "$PAIRED" -gt 0 ] 2>/dev/null && SUF="${SUF}_pairend"
PREFIX="${BASE}${SUF}"

# --- footprinting + calling_signal tee (pipeline pipelines/hint/pipeline.py) ---
WIG_OUT="$OUTDIR/${PREFIX}_calling_signal.wig"
HINT_ASSAY="ATAC"
[ "$A" = "DNASE" ] && HINT_ASSAY="DNase"
MCP_PY="$(_mcp_py)" || exit 3
TEE_ARGS=("$MCP_PY" "$HERE/run_footprinting_with_calling_signal.py"
  --bam "$BAM" --peaks "$PK"
  --output-location "$OUTDIR" --output-prefix "$PREFIX"
  --output-wig "$WIG_OUT" --assay "$HINT_ASSAY" "--organism=$ORGANISM")
[ "$BIAS" != "0" ] && [ "$A" = "DNASE" ] && TEE_ARGS+=(--bias-correction)
[ "$PAIRED" -gt 0 ] 2>/dev/null && TEE_ARGS+=(--paired-end)

echo "[hint] ${TEE_ARGS[*]}"
"${TEE_ARGS[@]}"
if [ ! -s "$WIG_OUT" ]; then
  echo "[hint] calling_signal tee missing or empty: $WIG_OUT" >&2
  exit 1
fi

# --- canonical footprints.bed ---
OUT_BED="$OUTDIR/footprints.bed"
if [ -f "$OUTDIR/${PREFIX}.bed" ]; then
  cp "$OUTDIR/${PREFIX}.bed" "$OUT_BED"
else
  SEL=$(pick_largest "$OUTDIR" '*_HINT*.bed')
  if [ -n "$SEL" ]; then cp "$SEL" "$OUT_BED"; else echo "[hint] WARNING: no HINT bed produced" >&2; : > "$OUT_BED"; fi
fi
echo "[hint] done: $(wc -l < "$OUT_BED" | tr -d ' ') footprints -> $OUT_BED"
