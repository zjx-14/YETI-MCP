#!/usr/bin/env bash
# Prepare inputs that a caller's own image cannot produce. Runs in biotools.
#
# Several caller images lack tools their drivers invoke — measured: the centipede
# image has no samtools, access_atac has neither samtools nor macs2, mscentipede
# has no samtools. Upstream pairs each of these pipelines with biotools for
# exactly this reason (pipelines/*/pipeline.py carry both a tool sif and bio_sif);
# collapsing them to one image was a porting error, the same one that made Neph
# unrunnable.
#
# It only bites on fresh inputs: a pre-indexed BAM and explicit peaks hide it
# entirely, which is why the single-image versions passed testing. This step does
# the work up front so the caller never needs the missing tool.
set -euo pipefail

BAM=""; PEAKS=""; FASTA=""; OUTDIR=""; SAMPLE="sample"; MACS_GENOME=""; ASSAY=""
NEEDS_PEAKS=1; CHROMS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;;
    --ref-fasta) FASTA="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --sample) SAMPLE="$2"; shift 2;; --macs-genome) MACS_GENOME="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;;
    # Genome-wide callers (Neph, PIQ) never read peaks; calling them anyway would
    # burn a MACS2 run on output nobody opens.
    --needs-peaks) NEEDS_PEAKS="$2"; shift 2;;
    # Comma list (e.g. chr20,chr21). Empty / unsubstituted {chroms} = full genome.
    --chroms) CHROMS="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
for v in PEAKS FASTA ASSAY CHROMS MACS_GENOME; do case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac; done
if [ "$NEEDS_PEAKS" != "0" ] && [ -z "$PEAKS" ]; then
  if [ -z "$MACS_GENOME" ]; then
    echo "[prep-inputs] ERROR: --macs-genome is required before MACS2. hs was not assumed." >&2
    exit 2
  fi
  if [ -z "$ASSAY" ]; then
    echo "[prep-inputs] ERROR: --assay is required before MACS2. ATAC was not assumed." >&2
    exit 2
  fi
fi
mkdir -p "$OUTDIR"
HERE="$(cd "$(dirname "$0")" && pwd)"
if [ -z "$PEAKS" ] && [ -n "$BAM" ] && [ "$NEEDS_PEAKS" != "0" ]; then
  source "$HERE/assay.sh"
  assay_norm "$ASSAY" >/dev/null || {
    echo "[prep-inputs] ERROR: assay ${ASSAY:-<empty>} is unresolved. DNASE was not assumed." >&2
    exit 2
  }
fi

# --- format normalisation -------------------------------------------------
# CRAM/SAM/fragments.tsv.gz become a sorted indexed BAM, BED3 becomes a 10-column
# narrowPeak, and chromosome naming is reconciled between them. The naming check
# is the one that matters: chr1-vs-1 produces no error anywhere, just zero reads
# from every fetch and a clean-looking empty result.
python3 "$HERE/normalize_inputs.py" --bam "$BAM" --peaks "$PEAKS" \
  --ref-fasta "$FASTA" --outdir "$OUTDIR/normalized" || exit $?
if [ -f "$OUTDIR/normalized/normalized.bam" ]; then
  BAM="$OUTDIR/normalized/normalized.bam"
  printf '%s\n' "$BAM" > "$OUTDIR/bam.path"
fi
if [ -f "$OUTDIR/normalized/normalized_peaks.harmonised.narrowPeak" ]; then
  PEAKS="$OUTDIR/normalized/normalized_peaks.harmonised.narrowPeak"
  printf '%s\n' "$PEAKS" > "$OUTDIR/peaks.path"
elif [ -f "$OUTDIR/normalized/normalized_peaks.narrowPeak" ]; then
  PEAKS="$OUTDIR/normalized/normalized_peaks.narrowPeak"
  printf '%s\n' "$PEAKS" > "$OUTDIR/peaks.path"
fi
# fragments carry the +4/-5 correction already; tell the callers not to redo it
if [ -f "$OUTDIR/normalized/normalized.preshifted" ]; then
  printf '4/-5\n' > "$OUTDIR/pre_shifted.path"
  echo "[prep-inputs] input was a fragments file — marking it pre-shifted (+4/-5)"
fi

# --- BAM index ------------------------------------------------------------
if [ -n "$BAM" ] && [ ! -f "${BAM}.bai" ] && [ ! -f "${BAM%.bam}.bai" ]; then
  echo "[prep-inputs] indexing $BAM"
  samtools index "$BAM"
fi

# --- optional chromosome subset (partial-genome runs) ---------------------
# Filter peaks and subset the BAM so every caller — including Neph/PIQ that do
# not read peaks — only sees the requested chromosomes.
if [ -n "$CHROMS" ]; then
  printf '%s\n' "$CHROMS" > "$OUTDIR/chroms.path"
  # shellcheck disable=SC2206
  CHROM_ARR=(${CHROMS//,/ })
  echo "[prep-inputs] restricting to chromosomes: $CHROMS"

  if [ -n "$PEAKS" ] && [ -f "$PEAKS" ]; then
    FILTERED_PEAKS="$OUTDIR/peaks.chroms.bed"
    awk -v c="$CHROMS" '
      BEGIN { n = split(c, a, ","); for (i = 1; i <= n; i++) { gsub(/^ +| +$/, "", a[i]); if (a[i] != "") keep[a[i]] = 1 } }
      /^#/ || /^track/ { next }
      ($1 in keep) { print }
    ' "$PEAKS" > "$FILTERED_PEAKS"
    if [ ! -s "$FILTERED_PEAKS" ]; then
      echo "[prep-inputs] ERROR: no peaks remain after --chroms $CHROMS" >&2
      exit 2
    fi
    PEAKS="$FILTERED_PEAKS"
    printf '%s\n' "$PEAKS" > "$OUTDIR/peaks.path"
    echo "[prep-inputs] $(wc -l < "$PEAKS" | tr -d ' ') peaks after chrom filter -> $PEAKS"
  fi

  if [ -n "$BAM" ] && [ -f "$BAM" ]; then
    SUBSET_BAM="$OUTDIR/subset.chroms.bam"
    echo "[prep-inputs] samtools view -b -> $SUBSET_BAM"
    # Prefer regions that exist in the BAM header; missing chroms are skipped.
    KEEP_REGIONS=()
    for c in "${CHROM_ARR[@]}"; do
      [ -n "$c" ] || continue
      if samtools idxstats "$BAM" 2>/dev/null | awk -v c="$c" '$1 == c { found=1 } END { exit !found }'; then
        KEEP_REGIONS+=("$c")
      else
        echo "[prep-inputs] warn: chrom $c not in BAM header — skipping" >&2
      fi
    done
    if [ "${#KEEP_REGIONS[@]}" -eq 0 ]; then
      echo "[prep-inputs] ERROR: none of --chroms $CHROMS are present in BAM" >&2
      exit 2
    fi
    samtools view -b "$BAM" "${KEEP_REGIONS[@]}" > "$SUBSET_BAM"
    samtools index "$SUBSET_BAM"
    if [ "$(samtools view -c "$SUBSET_BAM" 2>/dev/null | head -1)" = "0" ]; then
      echo "[prep-inputs] ERROR: subset BAM is empty after --chroms $CHROMS" >&2
      exit 2
    fi
    BAM="$SUBSET_BAM"
    printf '%s\n' "$BAM" > "$OUTDIR/bam.path"
  fi
fi

# --- FASTA index ----------------------------------------------------------
if [ -n "$FASTA" ] && [ -f "$FASTA" ] && [ ! -f "${FASTA}.fai" ]; then
  echo "[prep-inputs] samtools faidx $FASTA"
  samtools faidx "$FASTA" 2>/dev/null || {
    # read-only reference: index a writable copy the caller can use instead
    cp -a "$FASTA" "$OUTDIR/reference.fa"
    samtools faidx "$OUTDIR/reference.fa"
    printf '%s\n' "$OUTDIR/reference.fa" > "$OUTDIR/reference.path"
    echo "[prep-inputs] reference not writable — indexed a copy at $OUTDIR/reference.fa"
  }
fi

# --- peaks, if the caller needs them and none were supplied ---------------
if [ -z "$PEAKS" ] && [ -n "$BAM" ] && [ "$NEEDS_PEAKS" != "0" ]; then
  if [ -z "$MACS_GENOME" ]; then
    echo "[prep-inputs] ERROR: --macs-genome is required before MACS2. hs was not assumed." >&2
    exit 2
  fi
  if [ -z "$ASSAY" ]; then
    echo "[prep-inputs] ERROR: --assay is required before MACS2. ATAC was not assumed." >&2
    exit 2
  fi
  echo "[prep-inputs] no --peaks given: calling them with MACS2"
  source "$HERE/assay.sh"
  A="$(assay_norm "$ASSAY")" || {
    echo "[prep-inputs] ERROR: assay ${ASSAY:-<empty>} is unresolved. DNASE was not assumed." >&2
    exit 2
  }
  FMT=BAM
  if [ "$(samtools view -c -f 1 "$BAM" 2>/dev/null | head -1)" -gt 0 ] 2>/dev/null; then FMT=BAMPE; fi
  case "$A" in
    ATAC|SCATAC|DEAMINASE) EXTRA=(--nomodel --shift -100 --extsize 200);;
    DNASE|PSEUDOCUTSITE|PRESHIFT45|PRESHIFT44) EXTRA=(--nomodel);;
    *)
      echo "[prep-inputs] ERROR: assay $A is unresolved. DNASE was not assumed." >&2
      exit 2
      ;;
  esac
  macs2 callpeak -t "$BAM" -f "$FMT" -g "$MACS_GENOME" -n "$SAMPLE" \
    --outdir "$OUTDIR/peaks" "${EXTRA[@]}" -q 0.05
  cp -f "$OUTDIR/peaks/${SAMPLE}_peaks.narrowPeak" "$OUTDIR/peaks.narrowPeak"
  PEAKS="$OUTDIR/peaks.narrowPeak"
  # MACS2 already ran on the chrom-subset BAM when --chroms was set.
  printf '%s\n' "$PEAKS" > "$OUTDIR/peaks.path"
  echo "[prep-inputs] $(wc -l < "$PEAKS" | tr -d ' ') peaks -> $PEAKS"
fi
echo "[prep-inputs] done"
