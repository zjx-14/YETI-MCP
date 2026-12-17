#!/usr/bin/env bash
# footprint-tools CALLS — runs in the vierstra/footprint_tools image.
# learn_dm -> detect -> learn_beta, all via ftd_launcher.py (the numpy2/genome_tools
# compatibility shim, copied verbatim from the pipeline). Precomputed bias model.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/py.sh"
source "$HERE/../_lib/assay.sh"
MCP_PY="$(_mcp_py)" || exit 3

BAM=""; REF=""; OUTDIR=""; ASSAY=""; THREADS=8; PRE_SHIFTED=""
BIAS="/app/footprint-tools/data/vierstra_et_al.6mer-model.txt"
FDR_LIST="0.001,0.01,0.05"; FDR_SHUFFLE_N=100; LEARN_BETA_FDR="0.05"; LEARN_BETA_EXP=10; LEARN_DM_THREADS=4
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --ref-fasta) REF="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;; --pre-shifted) PRE_SHIFTED="$2"; shift 2;; --threads) THREADS="$2"; shift 2;; --bias-model) BIAS="$2"; shift 2;;
    --fdr-list) FDR_LIST="$2"; shift 2;; --fdr-shuffle-n) FDR_SHUFFLE_N="$2"; shift 2;;
    --learn-beta-fdr) LEARN_BETA_FDR="$2"; shift 2;; --learn-beta-exp) LEARN_BETA_EXP="$2"; shift 2;;
    --learn-dm-threads) LEARN_DM_THREADS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
# --pre-shifted: the reads were already Tn5-corrected upstream, so this driver
# must not shift them again (+8). See assay_resolve in drivers/_lib/assay.sh.
ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
for r in BAM REF OUTDIR; do [ -n "${!r}" ] || { echo "missing --$(echo "$r"|tr A-Z_ a-z-)" >&2; exit 2; }; done
# Step 1 may have converted the input — a fragments file or CRAM is not a BAM,
# and footprint_tools aborts with "BAM-index not found for <the fragments file>",
# naming the path it was handed rather than the conversion it should have used.
# run_ft_prep.sh already resolves; this step was missed in the original sweep.
source "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/_lib/resolve_inputs.sh"
resolve_inputs
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
[ -f "$BIAS" ] || { echo "bias model not found in image: $BIAS — set --bias-model" >&2; exit 3; }
INTERVALS="$OUTDIR/intervals.sorted.bed"; [ -s "$INTERVALS" ] || { echo "missing $INTERVALS (run prep first)" >&2; exit 3; }

# --bam_offset is footprint-tools' own parameterization of the cut-site convention
# (DNase 0,-1 ; Tn5 4,-5). Sourced from the shared table so deaminase — which the
# old inline `*ATAC*` test silently treated as DNase — is handled too.
OFF="$(assay_bam_offset "$ASSAY")"
assay_report ft-calls "$ASSAY" "either convention"
LAUNCH="$MCP_PY $HERE/ftd_launcher.py"

echo "[ft-calls] learn_dm"
$LAUNCH learn_dm --bias_model_file "$BIAS" --bam_offset "$OFF" --n_threads "$LEARN_DM_THREADS" \
  --outfile "$OUTDIR/dm.json" "$INTERVALS" "$BAM" "$REF"
echo "[ft-calls] detect"
$LAUNCH detect --bias_model_file "$BIAS" --dispersion_model_file "$OUTDIR/dm.json" \
  --bam_offset "$OFF" --n_threads "$THREADS" --fdr_shuffle_n "$FDR_SHUFFLE_N" \
  --write_footprints "$FDR_LIST" --outprefix "$OUTDIR/detect" "$INTERVALS" "$BAM" "$REF"
echo "[ft-calls] learn_beta"
$LAUNCH learn_beta --fdr_cutoff "$LEARN_BETA_FDR" --exp_cutoff "$(printf '%.0f' "$LEARN_BETA_EXP")" \
  --outfile "$OUTDIR/beta.txt" "$OUTDIR/detect.bedgraph"
echo "[ft-calls] done -> $OUTDIR/detect.bedgraph, dm.json, beta.txt"
