#!/usr/bin/env bash
# ACCESS-ATAC driver — faithful port of the validated HPC pipeline, restructured to
# run INSIDE access_atac.sif as one entrypoint.
#
# Ports pipelines/access_atac/pipeline.py (deaminase footprinting). Vendor Python
# is drivers/access_atac/vendor, copied from pipeline commit fa2921f. The image
# copy is only a fallback for local debugging via --vendor or ACCESS_ATAC_VENDOR_DIR.
#
# Requires (in image): python3 + pysam/pyBigWig/pyranges, wigToBigWig, MACS2, samtools.
#
# Registry command:
#   bash {drivers}/access_atac/run_access_atac.sh --bam {bam} --peaks {peaks} \
#        --ref-fasta {genome_fasta} --chrom-sizes {chrom_sizes} \
#        --macs-genome {genome_size} --outdir {outdir} \
#        --sample {sample} --threads {threads} --assay {assay} \
#        --pre-shifted {pre_shifted}
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/../_lib/resolve_inputs.sh"
source "$HERE/../_lib/py.sh"
MCP_PY="$(_mcp_py)" || exit 3

BAM=""; PEAKS=""; FASTA=""; CHROM_SIZES=""; OUTDIR=""; SAMPLE="sample"; THREADS=16
NAKED_BAM=""; SKIP_BIAS=1; FDR="0.01"; KMER=5; FP_WINDOW=10; FLANK_WINDOW=10; SMOOTH_WINDOW=3
MIN_COVERAGE=10; MACS_GENOME=""; PRE_SHIFTED=""; ASSAY=""
VENDOR="${ACCESS_ATAC_VENDOR_DIR:-}"
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --ref-fasta) FASTA="$2"; shift 2;;
    --chrom-sizes) CHROM_SIZES="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --sample) SAMPLE="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --naked-bam) NAKED_BAM="$2"; shift 2;;
    --skip-bias-correction) SKIP_BIAS=1; shift;;
    --no-skip-bias-correction) SKIP_BIAS=0; shift;;
    --fdr) FDR="$2"; shift 2;;
    --k-mer) KMER="$2"; shift 2;;
    --fp-window) FP_WINDOW="$2"; shift 2;;
    --flank-window) FLANK_WINDOW="$2"; shift 2;;
    --smooth-window) SMOOTH_WINDOW="$2"; shift 2;;
    --min-coverage) MIN_COVERAGE="$2"; shift 2;;
    --macs-genome) MACS_GENOME="$2"; shift 2;;
    --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;;
    --vendor) VENDOR="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
case "$MACS_GENOME" in "{"*) MACS_GENOME="";; esac
for req in BAM FASTA CHROM_SIZES OUTDIR; do
  [ -n "${!req}" ] || { echo "missing --$(echo "$req" | tr '[:upper:]' '[:lower:]' | tr '_' '-')" >&2; exit 2; }
done
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
source "$HERE/../_lib/assay.sh"
for v in PEAKS NAKED_BAM PRE_SHIFTED ASSAY; do case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac; done
[ -n "$ASSAY" ] || { echo "[access] ERROR: --assay is required. ATAC was not assumed." >&2; exit 2; }
# Same Tn5 +4/-5 rule as every other caller. DNase and pseudo-cutsite keep the
# 5' base (start+0 / end-1). prepare_run and run_prepare_inputs.sh already
# record whether +4/-5 is in the BAM. This step reads that record and the
# assay. It does not infer either from the filename.
RESOLVED_ASSAY="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
read -r FWD REV <<EOF_SHIFT
$(assay_bam_to_bw_shift "$ASSAY" "$PRE_SHIFTED")
EOF_SHIFT
[ -n "$FWD" ] && [ -n "$REV" ] || { echo "[access] ERROR: cut shift was not resolved." >&2; exit 2; }
case "$RESOLVED_ASSAY" in
  ATAC|SCATAC|DEAMINASE) PRIOR="raw" ;;
  PRESHIFT45) PRIOR="already_4/-5" ;;
  PRESHIFT44) PRIOR="already_4/-4" ;;
  DNASE|PSEUDOCUTSITE) PRIOR="no_tn5" ;;
  *) PRIOR="$RESOLVED_ASSAY" ;;
esac
case "${SKIP_BIAS_CORRECTION:-}" in 1|true|TRUE|yes|YES) SKIP_BIAS=1;; 0|false|FALSE|no|NO) SKIP_BIAS=0;; esac
if [ -z "$VENDOR" ]; then
  VENDOR="$HERE/vendor"
fi
[ -d "$VENDOR/preprocessing" ] || {
  echo "ACCESS vendor not found at ${VENDOR:-$HERE/vendor}." >&2
  echo "Stage the vendor scripts under drivers/access_atac/vendor, or pass --vendor / ACCESS_ATAC_VENDOR_DIR." >&2
  echo "The pipeline checkout is not consulted." >&2
  exit 3
}
GF="$VENDOR/footprinting/get_footprints.py"
EF="$VENDOR/footprinting/estimate_footprint_score.py"
if ! grep -q '_merge_intervals_max_score' "$GF" 2>/dev/null; then
  echo "[access] ERROR: $GF is not the benchmark pipeline vendor (missing _merge_intervals_max_score)." >&2
  echo "[access] Bind {access_atac_vendor}:/access_atac/vendor:ro — do not use the image vendor." >&2
  exit 3
fi
if ! grep -q 'fetch_bigwig_padded' "$EF" 2>/dev/null; then
  echo "[access] ERROR: $EF is not the benchmark pipeline vendor (missing fetch_bigwig_padded)." >&2
  exit 3
fi
echo "[access] vendor=$VENDOR (pipeline parity)"
export PYTHONPATH="$VENDOR:${PYTHONPATH:-}"

PRE="$SAMPLE"
SIG="$OUTDIR/signal"; BIAS="$OUTDIR/bias"; FPD="$OUTDIR/footprints"; PKD="$OUTDIR/peaks"
mkdir -p "$SIG" "$BIAS" "$FPD" "$PKD"
command -v samtools >/dev/null 2>&1 && [ ! -f "${BAM}.bai" ] && samtools index "$BAM" || true

# --- peaks: use provided narrowPeak, else MACS2 ---
NARROW="$OUTDIR/peaks.narrowPeak"
# copy_peaks: no-op when the source already IS the destination. With
# peaks_source=internal the prepare-inputs step writes $OUTDIR/peaks.narrowPeak
# and records it in peaks.path, so resolve_inputs hands that same path back as
# --peaks. A bare `cp src src` exits non-zero ("are the same file") and, under
# set -e, killed the whole ACCESS step after MACS2 had already succeeded.
copy_peaks() {
  if [ "$1" -ef "$2" ] 2>/dev/null; then
    echo "[access] peaks already at $2 — skipping copy"
  else
    cp -f "$1" "$2"
  fi
}
if [ -n "$PEAKS" ] && [ -s "$PEAKS" ]; then
  copy_peaks "$PEAKS" "$NARROW"
else
  if [ -z "$MACS_GENOME" ]; then
    echo "[access] ERROR: --macs-genome is required when peaks are not supplied. hs was not assumed." >&2
    exit 2
  fi
  echo "[access] MACS2 callpeak"
  macs2 callpeak -t "$BAM" -f BAMPE -g "$MACS_GENOME" -n "$SAMPLE" --outdir "$PKD" \
    --nomodel --shift -100 --extsize 200 -q 0.05
  copy_peaks "$PKD/${SAMPLE}_peaks.narrowPeak" "$NARROW"
fi
# narrowPeak -> merged bed3 (port of narrowpeak_to_bed3 + merge_overlapping_bed3)
PEAKS_BED="$OUTDIR/peaks.bed"
"$MCP_PY" - "$NARROW" "$PEAKS_BED" <<'PY'
import sys
src, out = sys.argv[1], sys.argv[2]
iv = {}
with open(src) as fh:
    for line in fh:
        f = line.rstrip("\n").split("\t")
        if len(f) < 3: continue
        try: s, e = int(f[1]), int(f[2])
        except ValueError: continue
        if e > s: iv.setdefault(f[0], []).append((s, e))
def chrom_key(c):
    b = c[3:] if c.startswith("chr") else c
    return (0, int(b)) if b.isdigit() else (1, b)
with open(out, "w") as o:
    for c in sorted(iv, key=chrom_key):
        merged = []
        for s, e in sorted(iv[c]):
            if merged and s <= merged[-1][1]: merged[-1][1] = max(merged[-1][1], e)
            else: merged.append([s, e])
        for s, e in merged:
            o.write(f"{c}\t{s}\t{e}\n")
PY

# --- signals ---
echo "[access] access edit-fraction signal"
# NOTE: bam_to_bw_access.py takes NO --ref_fasta. It reads edit fractions straight
# off the BAM's MD/sequence, so passing one is rejected outright by argparse. The
# reference is only needed later, by the k-mer bias model.
"$MCP_PY" "$VENDOR/preprocessing/bam_to_bw_access.py" --bam_file "$BAM" --peak_file "$PEAKS_BED" \
  --out_type fraction --min_coverage "$MIN_COVERAGE" --chrom_size_file "$CHROM_SIZES" \
  --out_dir "$SIG" --out_name "${PRE}.access.raw"
# bam_to_bw_atac.py computes start+forward_shift / end-reverse_shift.
# FWD/REV come from assay plus the prep record: Tn5 raw applies +4/-5 once;
# already 4/-5 applies 0/0; DNase and pseudo-cutsite use 0/1. The filename
# is not a correction record.
echo "[access] cut signal assay=$RESOLVED_ASSAY prior=$PRIOR forward=$FWD reverse=$REV"
printf '%s\n' \
  "input_bam=$BAM" \
  "assay=$ASSAY" \
  "assay_resolved=$RESOLVED_ASSAY" \
  "pre_shifted=${PRE_SHIFTED:-unset}" \
  "forward_shift=$FWD" \
  "reverse_shift=$REV" \
  "shift_source=assay_and_pre_shifted_record" \
  "prior_correction=$PRIOR" \
  "filename_not_used=1" \
  > "$SIG/tn5_signal_provenance.txt"
"$MCP_PY" "$VENDOR/preprocessing/bam_to_bw_atac.py" --bam_file "$BAM" --peak_file "$PEAKS_BED" \
  --chrom_size_file "$CHROM_SIZES" --out_dir "$SIG" --out_name "${PRE}.atac.raw" \
  --forward_shift "$FWD" --reverse_shift "$REV"

# --- footprint obs/exp (bias correction optional; deaminase benchmark skips) ---
OBS_BW="$SIG/${PRE}.access.norm.bw"
EXP_BW="$SIG/${PRE}.access.exp.bw"
if [ "$SKIP_BIAS" = "1" ]; then
  OBS_BW="$SIG/${PRE}.access.raw.bw"
  EXP_BW="$SIG/${PRE}.atac.raw.bw"
  echo "[access] skip_bias_correction=true — obs=${PRE}.access.raw.bw exp=${PRE}.atac.raw.bw"
elif [ -n "$NAKED_BAM" ]; then
  command -v samtools >/dev/null 2>&1 && [ ! -f "${NAKED_BAM}.bai" ] && samtools index "$NAKED_BAM" || true
  echo "[access] estimate k-mer bias from naked BAM"
  "$MCP_PY" "$VENDOR/kmer_bias_model/estimate_bias_access.py" --bam_file "$NAKED_BAM" \
    --bed_file "$PEAKS_BED" --ref_fasta "$FASTA" --k_mer "$KMER" --out_dir "$BIAS" --out_name "${PRE}.kmer"
  BIAS_TABLE="$BIAS/${PRE}.kmer.txt"
  echo "[access] generate bias signal"
  "$MCP_PY" "$VENDOR/kmer_bias_model/generate_bias_signal.py" --peak_file "$PEAKS_BED" --ref_fasta "$FASTA" \
    --bias_table_file "$BIAS_TABLE" --chrom_size_file "$CHROM_SIZES" --out_dir "$BIAS" --out_name "${PRE}.access.bias"
  echo "[access] double-strand bias correction"
  "$MCP_PY" "$VENDOR/bias_correction/correct_bias_by_expectation_double_strand.py" \
    --bw_raw_forward "$SIG/${PRE}.access.raw.bw" --bw_raw_reverse "$SIG/${PRE}.access.raw.bw" \
    --bw_bias_forward "$BIAS/${PRE}.access.bias.forward.bw" --bw_bias_reverse "$BIAS/${PRE}.access.bias.reverse.bw" \
    --peak_file "$PEAKS_BED" --out_dir "$SIG" --out_name "${PRE}.access" --chrom_size_file "$CHROM_SIZES"
  if [ ! -s "$OBS_BW" ]; then
    echo "[access] ERROR: naked-DNA bias correction did not write ${PRE}.access.norm.bw." >&2
    echo "[access] The footprint caller is not started on the uncorrected signals." >&2
    exit 2
  fi
else
  echo "[access] skip_bias_correction=false but no --naked-bam; refusing uniform k-mer fallback" >&2
  echo "[access] Provide --naked-bam or use --skip-bias-correction (pipeline deaminase default)." >&2
  exit 2
fi
for f in "$OBS_BW" "$EXP_BW"; do
  [ -s "$f" ] || { echo "[access] missing signal bigwig: $f" >&2; exit 1; }
done

echo "[access] footprint scores"
"$MCP_PY" "$VENDOR/footprinting/estimate_footprint_score.py" \
  --bw_obs_file "$OBS_BW" --bw_exp_file "$EXP_BW" \
  --fp_window "$FP_WINDOW" --flank_window "$FLANK_WINDOW" --smooth_window "$SMOOTH_WINDOW" \
  --peak_file "$PEAKS_BED" --out_dir "$FPD" --out_name "$PRE" --chrom_size_file "$CHROM_SIZES"
echo "[access] p-values"
"$MCP_PY" "$VENDOR/footprinting/get_p_value.py" \
  --bw_obs_file "$FPD/${PRE}.obs.fs.bw" --bw_exp_file "$FPD/${PRE}.exp.fs.bw" \
  --peak_file "$PEAKS_BED" --out_dir "$FPD" --out_name "$PRE" --chrom_size_file "$CHROM_SIZES"
echo "[access] call footprints FDR=$FDR"
"$MCP_PY" "$VENDOR/footprinting/get_footprints.py" --bw_file "$FPD/${PRE}.pvalue.bw" --fdr "$FDR" \
  --out_dir "$FPD" --out_name "${PRE}.fdr${FDR}"

# --- footprints.bed: col5 = -log10(p); backfill from pvalue.bw when BED score missing ---
SRC="$FPD/${PRE}.fdr${FDR}.bed"
OUT_BED="$OUTDIR/footprints.bed"
PVAL_BW="$FPD/${PRE}.pvalue.bw"
if [ -s "$SRC" ]; then
  BW_ARG=()
  [ -s "$PVAL_BW" ] && BW_ARG=(--pvalue-bw "$PVAL_BW")
  "$MCP_PY" "$HERE/access_atac_bed.py" --src "$SRC" --out "$OUT_BED" "${BW_ARG[@]}"
else
  echo "[access] WARNING: no FDR bed produced — writing empty footprints.bed" >&2
  : > "$OUT_BED"
fi
echo "[access] done: $(wc -l < "$OUT_BED" | tr -d ' ') footprints -> $OUT_BED"
