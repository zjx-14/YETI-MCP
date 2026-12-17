#!/usr/bin/env bash
# FLR PREP phase — runs in the biotools image (needs pysam + numpy).
# For each per-motif FIMO file under --fimo-root, builds the work-dir tables via
# flr_prep_cli.py (wraps the verbatim flr_one_motif.py prep). Per-motif dir:
#   <outdir>/by_motif/<tag>/work/
# FIMO layout: a fimo.tsv file, or a tree of <...>/fimo.tsv[.gz].
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; REF=""; FIMO_ROOT=""; OUTDIR=""; ASSAY=""; ATAC_SHIFT=0; PRE_SHIFTED=""
PADLEN=25; MAX_SITES=50000; FILTER_CHROMS=0; TF_LIST=""
CANDIDATE_FILTER="dhs"; TRAIN_PEAKS="dhs"
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;; --ref-fasta) REF="$2"; shift 2;;
    --fimo-root) FIMO_ROOT="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;; --pre-shifted) PRE_SHIFTED="$2"; shift 2;; --atac-shift) ATAC_SHIFT="$2"; shift 2;;
    --padlen) PADLEN="$2"; shift 2;; --max-motif-sites) MAX_SITES="$2"; shift 2;;
    --filter-to-bam-chroms) FILTER_CHROMS="$2"; shift 2;;
    --tf-list) TF_LIST="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
# --pre-shifted: the reads were already Tn5-corrected upstream, so this driver
# must not shift them again (+8). See assay_resolve in drivers/_lib/assay.sh.
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
# Unresolved registry placeholders arrive as literal "{tf_list}".
case "$TF_LIST" in ""|"{"*) TF_LIST="";; esac
for req in BAM PEAKS REF FIMO_ROOT OUTDIR; do
  [ -n "${!req}" ] || { echo "missing --$(echo "$req" | tr '[:upper:]' '[:lower:]' | tr '_' '-')" >&2; exit 2; }
done
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
command -v samtools >/dev/null 2>&1 && { [ ! -f "${BAM}.bai" ] && samtools index "$BAM" || true; [ ! -f "${REF}.fai" ] && samtools faidx "$REF" || true; }

# enumerate per-motif FIMO files
if [ -f "$FIMO_ROOT" ]; then FIMOS=("$FIMO_ROOT")
else mapfile -t FIMOS < <(find -L "$FIMO_ROOT" \( -name 'fimo.tsv' -o -name 'fimo.tsv.gz' \) 2>/dev/null | sort); fi
[ "${#FIMOS[@]}" -gt 0 ] || { echo "no fimo.tsv under $FIMO_ROOT" >&2; exit 3; }

# Optional TF allow-list: FIMO layout <root>/<TF>/<ACCESSION>/fimo.tsv
if [ -n "$TF_LIST" ] && [ -f "$TF_LIST" ]; then
  declare -A ALLOW=()
  while IFS= read -r line || [ -n "$line" ]; do
    t="${line%%#*}"; t="$(echo "$t" | tr -d '[:space:]')"
    [ -n "$t" ] || continue
    ALLOW["${t^^}"]=1
  done < "$TF_LIST"
  FILTERED=()
  for FIMO in "${FIMOS[@]}"; do
    # parent of fimo = accession; parent of that = TF folder
    ACC_DIR="$(dirname "$FIMO")"
    TF_DIR="$(basename "$(dirname "$ACC_DIR")")"
    # also accept accession-only trees where TF==accession parent name
    KEY="${TF_DIR^^}"
    if [ -n "${ALLOW[$KEY]+x}" ]; then FILTERED+=("$FIMO"); continue; fi
    # fallback: basename of accession dir if layout is <root>/<TF>/fimo.tsv
    KEY2="$(basename "$ACC_DIR")"
    KEY2="${KEY2^^}"
    if [ -n "${ALLOW[$KEY2]+x}" ]; then FILTERED+=("$FIMO"); fi
  done
  FIMOS=("${FILTERED[@]}")
  echo "[flr-prep] tf-list filter: ${#FIMOS[@]} motifs kept from $TF_LIST"
  [ "${#FIMOS[@]}" -gt 0 ] || { echo "tf-list filter removed every fimo.tsv — check TF name spelling vs FIMO folders" >&2; exit 3; }
fi

n=0
for FIMO in "${FIMOS[@]}"; do
  # tag from the FIMO's parent dir name (unique per motif); fall back to an index
  TAG="$(basename "$(dirname "$FIMO")")"; [ "$TAG" = "." ] && TAG="motif_$n"
  WORK="$OUTDIR/by_motif/$TAG/work"; mkdir -p "$WORK"
  echo "[flr-prep] $TAG"
  python3 "$HERE/flr_prep_cli.py" --bam "$BAM" --peak "$PEAKS" --ref "$REF" --fimo "$FIMO" \
    --work "$WORK" --assay "$ASSAY" --atac-shift "$ATAC_SHIFT" --padlen "$PADLEN" \
    --max-motif-sites "$MAX_SITES" --filter-to-bam-chroms "$FILTER_CHROMS" \
    --candidate-filter "$CANDIDATE_FILTER" --train-peaks "$TRAIN_PEAKS" \
    || echo "[flr-prep] $TAG prep failed — skipping" >&2
  n=$((n+1))
done
echo "[flr-prep] done: $n motifs -> $OUTDIR/by_motif"
