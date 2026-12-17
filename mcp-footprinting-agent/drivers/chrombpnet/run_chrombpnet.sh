#!/usr/bin/env bash
# ChromBPNet driver — faithful port of the validated HPC pipeline
# (pipelines/chrombpnet/pipeline.py steps 0-8.2 + chrombpnet_benchmark/chrombpnet_bed.py),
# restructured to run INSIDE chrombpnet.sif as one entrypoint.
#
# GPU tool. `chrombpnet`, `samtools`, `bedtools`, `modisco`, `h5py`, `pyBigWig` are
# provided by the image; this repo supplies only the orchestration + the two
# chrombpnet-1.0.1 patches under vendor/ (bind-mounted, see registry container.binds).
#
# Assays: ATAC-seq, scATAC (-> -d ATAC) and DNase-seq (-> -d DNASE).
# Deaminase is NOT supported upstream yet and is rejected (see --assay handling).
#
# Steps (mirroring pipeline.py):
#   0    preflight            2.1 blacklist slop + peak filter    2.2 main chrom sizes
#   3    prep splits          4   prep nonpeaks                   5   bias model  (GPU)
#   6    chrombpnet train     7   marginal footprints (GPU)       8   deliverables + BED
#
# Registry command:
#   bash {drivers}/chrombpnet/run_chrombpnet.sh --bam {bam} --peaks {peaks} \
#        --outdir {outdir} --assay {assay} --genome-fasta {genome_fasta} \
#        --chrom-sizes {chrom_sizes} --blacklist {blacklist} --threads {threads}
set -euo pipefail
export PYTHONNOUSERSITE=1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; OUTDIR=""; ASSAY=""; REF=""; CHROM_SIZES=""; BLACKLIST=""
THREADS=8; FILE_PREFIX=""; BIAS_THRESHOLD=""; BIAS_NUM_SAMPLES="10000"
BIAS_THRESHOLD_DNASE="0.8"; BIAS_THRESHOLD_ATAC="0.5"
TRAIN_BS=32; FP_BS=32; BLACKLIST_SLOP=1057
TEST_CHROMS="chr1 chr3 chr6"; VALID_CHROMS="chr8 chr20"
PLUS_SHIFT=""; MINUS_SHIFT=""; PRE_SHIFTED=""; SKIP_BIAS=0; BIAS_MODEL=""
GPU_DEVICE="0"; DRIVERS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DNASE_REF=""; ATAC_REF=""
FP_THRESHOLD="0.01"; FP_MIN_WIDTH=1; FP_OUTPUTLEN=1000

while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;;
    --genome-fasta) REF="$2"; shift 2;;
    --chrom-sizes) CHROM_SIZES="$2"; shift 2;;
    --blacklist) BLACKLIST="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --file-prefix) FILE_PREFIX="$2"; shift 2;;
    --bias-threshold) BIAS_THRESHOLD="$2"; shift 2;;
    --bias-num-samples) BIAS_NUM_SAMPLES="$2"; shift 2;;
    --train-batch-size) TRAIN_BS="$2"; shift 2;;
    --footprint-batch-size) FP_BS="$2"; shift 2;;
    --blacklist-slop-bp) BLACKLIST_SLOP="$2"; shift 2;;
    --test-chroms) TEST_CHROMS="$2"; shift 2;;
    --valid-chroms) VALID_CHROMS="$2"; shift 2;;
    --plus-shift) PLUS_SHIFT="$2"; shift 2;;
    --minus-shift) MINUS_SHIFT="$2"; shift 2;;
    --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    # Skip step 5 and reuse an existing bias .h5 (the intended deaminase route:
    # transferred DNase bias). Also useful to re-run training with a fixed bias model.
    --bias-model) BIAS_MODEL="$2"; SKIP_BIAS=1; shift 2;;
    --skip-bias) SKIP_BIAS=1; shift 1;;
    --dnase-ref-motifs) DNASE_REF="$2"; shift 2;;
    --atac-ref-motifs) ATAC_REF="$2"; shift 2;;
    --gpu-device) GPU_DEVICE="$2"; shift 2;;
    --footprint-threshold) FP_THRESHOLD="$2"; shift 2;;
    --footprint-min-width) FP_MIN_WIDTH="$2"; shift 2;;
    --footprint-outputlen) FP_OUTPUTLEN="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
[ -n "$BAM" ] && [ -n "$PEAKS" ] && [ -n "$OUTDIR" ] || {
  echo "usage: --bam --peaks --outdir required" >&2; exit 2; }
[ -n "$REF" ] || { echo "[chrombpnet] --genome-fasta is required" >&2; exit 2; }
[ -n "$CHROM_SIZES" ] || { echo "[chrombpnet] --chrom-sizes is required" >&2; exit 2; }
[ -n "$BLACKLIST" ] || {
  echo "[chrombpnet] --blacklist is required (ENCODE blacklist BED; set references.blacklist in config.yaml)" >&2
  exit 2; }
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"

# --- assay -> chrombpnet -d flag (port of assay_router.chrombpnet_assay_flag) ---
# atac_cuts assays (ATAC-seq, scATAC) -> ATAC ; everything else -> DNASE.
A=$(echo "$ASSAY" | tr '[:lower:]' '[:upper:]')
case "$A" in
  *DEAMINASE*|*PSEUDO-CUTSITE*|*PSEUDO_CUTSITE*)
    echo "[chrombpnet] ERROR: assay '$ASSAY' is not supported yet." >&2
    echo "[chrombpnet] ChromBPNet is validated for ATAC-seq, scATAC and DNase-seq." >&2
    echo "[chrombpnet] The deaminase route (transferred DNase bias + skip step 5) is not" >&2
    echo "[chrombpnet] finished upstream. To try it manually once a DNase bias model exists:" >&2
    echo "[chrombpnet]     --assay DNase --bias-model /path/to/<sample>_bias.h5" >&2
    exit 3;;
  *SCATAC*|*ATAC*) D_FLAG="ATAC";;
  *DNASE*) D_FLAG="DNASE";;
  *) echo "[chrombpnet] unrecognized assay '$ASSAY' — defaulting to ATAC" >&2; D_FLAG="ATAC";;
esac

# --plus-shift/--minus-shift declare the shift ALREADY in the BAM. ChromBPNet
# applies delta = its -d ATAC target (+4/−4) minus that declaration.
# Cell Ranger data is already +4/−5, so declare 4 and -5. Declaring 0/0 would
# add the full ATAC +4/−4 on top of cut-centered reads. `-d ATAC` stays: the
# library is still Tn5, so the ATAC bias model and motif refs remain.
. "$(cd "$(dirname "$0")" && pwd)/../_lib/assay.sh"
RESOLVED_ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
if [ -z "$PLUS_SHIFT$MINUS_SHIFT" ]; then
  DECLARED=$(assay_declared_cut_shift "$RESOLVED_ASSAY")
  if [ -n "$DECLARED" ]; then
    read -r PLUS_SHIFT MINUS_SHIFT <<EOF_RS
$DECLARED
EOF_RS
    echo "[chrombpnet] $RESOLVED_ASSAY: declaring shift already in the BAM" >&2
    echo "[chrombpnet] --plus-shift $PLUS_SHIFT --minus-shift $MINUS_SHIFT (-d $D_FLAG kept)." >&2
  fi
fi

if [ -z "$BIAS_THRESHOLD" ]; then
  if [ "$D_FLAG" = "DNASE" ]; then
    BIAS_THRESHOLD="${BIAS_THRESHOLD_DNASE:-0.8}"
  else
    BIAS_THRESHOLD="${BIAS_THRESHOLD_ATAC:-0.5}"
  fi
fi

# Motif-pair refs shipped with this driver.
[ -n "$DNASE_REF" ] || DNASE_REF="$HERE/vendor/DNASE.ref.minimal.txt"
[ -n "$ATAC_REF" ] || ATAC_REF="$HERE/vendor/ATAC.ref.minimal.txt"
for ref in "$DNASE_REF" "$ATAC_REF"; do
  [ -f "$ref" ] || { echo "[chrombpnet] missing motif-pair ref: $ref" >&2; exit 3; }
done

mkdir -p "$OUTDIR"
PRE="$OUTDIR/preprocess"; BIAS_OUT="$OUTDIR/bias_model"; MAIN_OUT="$OUTDIR/chrombpnet_model"
LOGD="$OUTDIR/log"; DELIV="$OUTDIR/deliverables"
mkdir -p "$PRE" "$LOGD"
: > "$LOGD/step_manifest.txt"

[ -n "$FILE_PREFIX" ] || FILE_PREFIX="$(basename "${BAM%.*}")"
FOLD_PREFIX="$PRE/fold_0"; FOLD_JSON="${FOLD_PREFIX}.json"
NONPEAKS_PREFIX="$PRE/sample_nonpeaks"; NONPEAKS_BED="${NONPEAKS_PREFIX}_negatives.bed"
PEAKS_NB="$PRE/peaks_no_blacklist.bed"; MAIN_SIZES="$PRE/hg38.main_chrom.sizes"

export CUDA_VISIBLE_DEVICES="$GPU_DEVICE"
export OMP_NUM_THREADS="$THREADS"
export TF_NUM_INTRAOP_PARALLELISM_THREADS="$THREADS"
export TF_NUM_INTEROP_PARALLELISM_THREADS=2

step() {  # step() <id> <name> -- logs wall time to the manifest like pipeline.py
  local id="$1" name="$2"; shift 2
  echo "[chrombpnet $id] start ($name)"
  local t0; t0=$(date +%s)
  "$@"
  local t1; t1=$(date +%s)
  echo "$id elapsed_sec=$((t1 - t0))" >> "$LOGD/step_manifest.txt"
  echo "[chrombpnet $id] done ($((t1 - t0))s)"
}

# --- step 0: preflight ---------------------------------------------------------
step0_preflight() {
  local missing=0
  for pair in "BAM:$BAM" "PEAKS:$PEAKS" "REF:$REF" "CHROM_SIZES:$CHROM_SIZES" "BLACKLIST:$BLACKLIST"; do
    local label="${pair%%:*}" path="${pair#*:}"
    [ -f "$path" ] || { echo "[chrombpnet] missing $label: $path" >&2; missing=1; }
  done
  if [ ! -f "${BAM}.bai" ] && [ ! -f "${BAM%.*}.bai" ]; then
    echo "[chrombpnet] BAM index missing — indexing"
    samtools index -@ "$THREADS" "$BAM"
  fi
  [ "$missing" -eq 0 ] || { echo "[chrombpnet] preflight failed" >&2; exit 1; }

  command -v chrombpnet >/dev/null && command -v samtools >/dev/null \
    && command -v bedtools >/dev/null && command -v modisco >/dev/null && python -c "import h5py" \
    || { echo "[chrombpnet] SIF preflight failed: need chrombpnet/samtools/bedtools/modisco/h5py" >&2; exit 1; }
  samtools quickcheck "$BAM" || { echo "[chrombpnet] samtools quickcheck failed for $BAM" >&2; exit 1; }

  # Report where chrombpnet is installed: the vendor patches (registry container.binds)
  # target /scratch/chrombpnet/chrombpnet/. A different path here means the binds are
  # not landing and --plus-shift/--minus-shift will be ignored by chrombpnet 1.0.1.
  local pkg; pkg=$(python -c "import chrombpnet,os;print(os.path.dirname(chrombpnet.__file__))" 2>/dev/null || echo "?")
  echo "[chrombpnet] chrombpnet package dir: $pkg"
  if [ -n "$PLUS_SHIFT$MINUS_SHIFT" ] && [ "$pkg" != "/scratch/chrombpnet/chrombpnet" ]; then
    echo "[chrombpnet] WARNING: --plus-shift/--minus-shift need the vendor patches bound over" >&2
    echo "[chrombpnet] $pkg/{pipelines,parsers}.py — update container.binds in registry/tools.yaml." >&2
  fi
}

# --- step 2.1: blacklist slop + peak filter ------------------------------------
step2_1_blacklist() {
  bedtools slop -i "$BLACKLIST" -g "$CHROM_SIZES" -b "$BLACKLIST_SLOP" > "$PRE/blacklist_slop.bed"
  bedtools intersect -v -a "$PK" -b "$PRE/blacklist_slop.bed" > "$PEAKS_NB"
  echo "[chrombpnet] peaks after blacklist filter: $(wc -l < "$PEAKS_NB" | tr -d ' ')"
}

# --- step 2.2: main chromosomes only (chr1-22, X, Y) ---------------------------
step2_2_main_chrom_sizes() {
  awk '($1 ~ /^chr([1-9]|1[0-9]|2[0-2])$/ || $1 == "chrX" || $1 == "chrY") {print}' \
    "$CHROM_SIZES" > "$MAIN_SIZES"
}

# --- step 3: train/valid/test splits -------------------------------------------
step3_prep_splits() {
  # shellcheck disable=SC2086
  chrombpnet prep splits -c "$MAIN_SIZES" -tcr $TEST_CHROMS -vcr $VALID_CHROMS -op "$FOLD_PREFIX"
}

# --- step 4: GC-matched non-peak negatives -------------------------------------
step4_prep_nonpeaks() {
  rm -rf "${NONPEAKS_PREFIX}_auxiliary" "$NONPEAKS_BED"
  chrombpnet prep nonpeaks -g "$REF" -p "$PEAKS_NB" -c "$CHROM_SIZES" \
    -fl "$FOLD_JSON" -br "$BLACKLIST" -o "$NONPEAKS_PREFIX"
  [ -f "$NONPEAKS_BED" ] || { echo "[chrombpnet] nonpeaks BED missing: $NONPEAKS_BED" >&2; exit 1; }
}

ref_path_args() {  # per-assay single motif-pair ref, as in pipeline.py
  if [ "$D_FLAG" = "DNASE" ] && [ -f "$DNASE_REF" ]; then echo "--DNASE-ref-path $DNASE_REF";
  elif [ "$D_FLAG" = "ATAC" ] && [ -f "$ATAC_REF" ]; then echo "--ATAC-ref-path $ATAC_REF"; fi
}

shift_args() {
  local a=""
  [ -n "$PLUS_SHIFT" ] && a="$a --plus-shift $PLUS_SHIFT"
  [ -n "$MINUS_SHIFT" ] && a="$a --minus-shift $MINUS_SHIFT"
  echo "$a"
}

# --- step 5: bias model (GPU) --------------------------------------------------
step5_bias() {
  for sub in models logs evaluation intermediates auxiliary; do rm -rf "$BIAS_OUT/$sub"; done
  mkdir -p "$BIAS_OUT"
  local extra=""
  if [ -n "$BIAS_NUM_SAMPLES" ] && [ "$BIAS_NUM_SAMPLES" -gt 0 ] 2>/dev/null; then
    extra="--num-samples $BIAS_NUM_SAMPLES"
  fi
  # shellcheck disable=SC2046,SC2086
  chrombpnet bias pipeline \
    -ibam "$BAM" -d "$D_FLAG" -g "$REF" -c "$CHROM_SIZES" \
    -p "$PEAKS_NB" -n "$NONPEAKS_BED" -fl "$FOLD_JSON" \
    -b "$BIAS_THRESHOLD" -o "$BIAS_OUT/" -fp "$FILE_PREFIX" -bs "$TRAIN_BS" \
    $extra $(ref_path_args) $(shift_args)
}

resolve_bias_h5() {
  if [ -n "$BIAS_MODEL" ]; then echo "$BIAS_MODEL"; return; fi
  if [ -f "$BIAS_OUT/models/${FILE_PREFIX}_bias.h5" ]; then
    echo "$BIAS_OUT/models/${FILE_PREFIX}_bias.h5"
  elif [ -f "$BIAS_OUT/models/bias.h5" ]; then
    echo "$BIAS_OUT/models/bias.h5"
  else
    echo "[chrombpnet] bias model missing under $BIAS_OUT/models" >&2; exit 1
  fi
}

# --- step 6: main model (GPU) --------------------------------------------------
step6_main() {
  for sub in models logs evaluation auxiliary footprint_bw; do rm -rf "$MAIN_OUT/$sub"; done
  mkdir -p "$MAIN_OUT"
  local bias; bias=$(resolve_bias_h5)
  [ -f "$bias" ] || { echo "[chrombpnet] bias model not a file: $bias" >&2; exit 1; }
  echo "[chrombpnet] bias model: $bias"
  # shellcheck disable=SC2046,SC2086
  chrombpnet pipeline \
    -ibam "$BAM" -d "$D_FLAG" -g "$REF" -c "$CHROM_SIZES" \
    -p "$PEAKS_NB" -n "$NONPEAKS_BED" -fl "$FOLD_JSON" \
    -b "$bias" -o "$MAIN_OUT/" -bs "$TRAIN_BS" \
    $(ref_path_args) $(shift_args)
  for f in "$MAIN_OUT/models/chrombpnet_nobias.h5" \
           "$MAIN_OUT/auxiliary/filtered.nonpeaks.bed" \
           "$MAIN_OUT/auxiliary/motif_to_pwm.tsv"; do
    [ -f "$f" ] || { echo "[chrombpnet] expected output missing: $f" >&2; exit 1; }
  done
}

# --- step 7: marginal footprints (GPU) -----------------------------------------
step7_footprints() {
  mkdir -p "$MAIN_OUT/footprint_bw"
  chrombpnet footprints \
    -m "$MAIN_OUT/models/chrombpnet_nobias.h5" \
    -r "$MAIN_OUT/auxiliary/filtered.nonpeaks.bed" \
    -g "$REF" -fl "$FOLD_JSON" \
    -op "$MAIN_OUT/footprint_bw/marginal_footprints" \
    -pwm_f "$MAIN_OUT/auxiliary/motif_to_pwm.tsv" \
    -bs "$FP_BS"
}

# --- step 8.1: deliverables ----------------------------------------------------
step8_deliverables() {
  mkdir -p "$DELIV"
  ln -sfn "$MAIN_OUT/models/chrombpnet_nobias.h5" "$DELIV/chrombpnet_nobias.h5"
  local fp_h5="$MAIN_OUT/auxiliary/chrombpnet_nobias_footprints.h5"
  [ -f "$fp_h5" ] && ln -sfn "$fp_h5" "$DELIV/chrombpnet_nobias_footprints.h5"
  ln -sfn "$MAIN_OUT/footprint_bw" "$DELIV/footprint_bw"
  [ -f "$MAIN_OUT/evaluation/overall_report.html" ] && \
    ln -sfn "$MAIN_OUT/evaluation/overall_report.html" "$DELIV/overall_report.html"
  for png in "$MAIN_OUT"/evaluation/chrombpnet_nobias*.png; do
    [ -f "$png" ] && ln -sfn "$png" "$DELIV/$(basename "$png")"
  done
  return 0
}

# --- step 8.2: H5 dataset summary (benchmarking helper, not official output) ----
step8_2_h5_summary() {
  local fp_h5="$MAIN_OUT/auxiliary/chrombpnet_nobias_footprints.h5"
  [ -f "$fp_h5" ] || { echo "[chrombpnet] no footprints H5 to summarize"; return 0; }
  python - "$fp_h5" "$DELIV/footprint_h5_summary.tsv" <<'PY'
import sys, h5py
src, out = sys.argv[1], sys.argv[2]
with h5py.File(src, "r") as inf, open(out, "w") as w:
    w.write("# NOT official ChromBPNet output; benchmarking helper\n")
    w.write("# source_h5\t" + src + "\n")
    def visitor(name, obj):
        if isinstance(obj, h5py.Dataset):
            w.write(f"{name}\tshape={obj.shape}\tdtype={obj.dtype}\n")
    inf.visititems(visitor)
PY
}

# --- step 9: marginal-footprint BED --------------------------------------------
# Port of chrombpnet_bed.export_footprint_bed. NOTE this is the *secondary* output:
# the canonical footprints.bed comes from the Fi-NeMo hit-calling chain
# (run_chrombpnet_contribs.sh + run_finemo_hits.sh), which the registry runs next.
step9_export_bed() {
  local rc=0
  python "$DRIVERS_DIR/chrombpnet_export_bed.py" \
    --caller-dir "$OUTDIR" --out "$OUTDIR/marginal_footprints.bed" \
    --threshold "$FP_THRESHOLD" --min-width "$FP_MIN_WIDTH" \
    --outputlen "$FP_OUTPUTLEN" || rc=$?
  if [ "$rc" -eq 3 ]; then
    # Exit 3 = only the marginal-footprints H5 exists; contribution scores must be
    # computed first (GPU), then export again.
    echo "[chrombpnet] no BigWigs/profile scores — running contribs_bw"
    local regions="$MAIN_OUT/auxiliary/30K_subsample_peaks.bed"
    [ -f "$regions" ] || regions="$MAIN_OUT/auxiliary/filtered.peaks.bed"
    [ -f "$regions" ] || { echo "[chrombpnet] no peak regions BED under $MAIN_OUT/auxiliary" >&2; exit 1; }
    local sizes="$MAIN_SIZES"; [ -f "$sizes" ] || sizes="$CHROM_SIZES"
    chrombpnet contribs_bw \
      -m "$MAIN_OUT/models/chrombpnet_nobias.h5" -r "$regions" \
      -g "$REF" -c "$sizes" \
      -op "$MAIN_OUT/footprint_bw/marginal_footprints_contribs" -pc profile
    python "$DRIVERS_DIR/chrombpnet_export_bed.py" \
      --caller-dir "$OUTDIR" --out "$OUTDIR/marginal_footprints.bed" \
      --threshold "$FP_THRESHOLD" --min-width "$FP_MIN_WIDTH" \
      --outputlen "$FP_OUTPUTLEN"
  elif [ "$rc" -ne 0 ]; then
    exit "$rc"
  fi
}

# --- decompress peaks if gzipped -----------------------------------------------
PK="$PEAKS"
if [ "${PK##*.}" = "gz" ]; then
  DEC="$PRE/$(basename "${PK%.gz}")"
  gunzip -c "$PK" > "$DEC"; PK="$DEC"
fi

echo "[chrombpnet] assay=$ASSAY -> -d $D_FLAG | bias_threshold=$BIAS_THRESHOLD | threads=$THREADS"
step 0   preflight                 step0_preflight
echo "[chrombpnet] step 1 (mapping) skipped — single BAM input"
step 2.1 blacklist_slop_intersect  step2_1_blacklist
step 2.2 main_chrom_sizes          step2_2_main_chrom_sizes
step 3   prep_splits               step3_prep_splits
step 4   prep_nonpeaks             step4_prep_nonpeaks
if [ "$SKIP_BIAS" -eq 1 ]; then
  echo "[chrombpnet] step 5 skipped (--skip-bias/--bias-model)"
else
  step 5 bias_model                step5_bias
fi
step 6   chrombpnet_train          step6_main
step 7   footprints                step7_footprints
step 8.1 deliverables              step8_deliverables
step 8.2 h5_summary                step8_2_h5_summary
step 9   export_bed                step9_export_bed

echo "[chrombpnet] training done. marginal footprints: $(wc -l < "$OUTDIR/marginal_footprints.bed" | tr -d ' ')"
echo "[chrombpnet] canonical footprints.bed comes from the Fi-NeMo chain (next steps)."
