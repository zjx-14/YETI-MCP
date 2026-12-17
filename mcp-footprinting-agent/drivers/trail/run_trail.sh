#!/usr/bin/env bash
# TRAIL driver — runs in biotools, which already carries pysam, numpy and scipy.
#
# TRAIL is the new method being benchmarked against the ported ones. It exists so
# the answer to "can this MCP compare a new caller against the published set on
# the same data" is demonstrable rather than asserted.
#
# Two steps, and the split is the design rather than packaging: `fit-bias` learns
# a k-mer cleavage propensity table ONCE per assay, `call` reuses it. Cleavage
# preference is a property of the enzyme, so the expensive part does not repeat
# per sample — unlike ChromBPNet, which relearns bias per dataset on a GPU.
#
# The package under trail/ here is a copy of the standalone project at
# ../../trail/trail. Edit that one and re-sync; this copy exists only because the
# drivers directory is what gets bind-mounted into the containers.
#
# Registry command:
#   bash {drivers}/trail/run_trail.sh --bam {bam} --peaks {peaks} \
#        --ref-fasta {genome_fasta} --outdir {outdir} --assay {assay}
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; FASTA=""; OUTDIR=""; ASSAY=""; PRE_SHIFTED=""; THREADS=4
BIAS_MODEL=""; SCALES="10,20,40,80,150"; MAX_REGIONS=""; ENTRY="-6.0"; MIN_CONF="0.02"; K=6
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;;
    --ref-fasta) FASTA="$2"; shift 2;; --outdir) OUTDIR="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;; --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;; --bias-model) BIAS_MODEL="$2"; shift 2;;
    --scales) SCALES="$2"; shift 2;; --max-regions) MAX_REGIONS="$2"; shift 2;;
    --entry-logprob) ENTRY="$2"; shift 2;; --min-confidence) MIN_CONF="$2"; shift 2;;
    --k) K="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$PEAKS" ] && [ -n "$OUTDIR" ] || {
  echo "usage: --bam --peaks --ref-fasta --outdir required" >&2; exit 2; }
mkdir -p "$OUTDIR"
resolve_inputs
for v in BIAS_MODEL SCALES MAX_REGIONS ENTRY MIN_CONF; do
  case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac
done
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
[ -n "$FASTA" ] && [ -f "$FASTA" ] || { echo "TRAIL needs --ref-fasta" >&2; exit 2; }

export PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}"

# TRAIL reads the assay itself (trail/cuts.py) rather than taking pre-shifted
# reads, so no BAM rewrite happens here. --pre-shifted maps onto the same
# resolution every other driver uses.
A="$(assay_resolve "$ASSAY" "$PRE_SHIFTED")" || exit $?
assay_report trail "$A" "its own cut-site handling"

# --- 1. bias model, fit once per assay -------------------------------------
if [ -z "$BIAS_MODEL" ] || [ ! -f "$BIAS_MODEL" ]; then
  BIAS_MODEL="$OUTDIR/bias_k${K}.json.gz"
  if [ ! -f "$BIAS_MODEL" ]; then
    echo "[trail] fitting the bias model (k=$K, assay=$A)"
    python3 -m trail.cli fit-bias --bam "$BAM" --fasta "$FASTA" --regions "$PEAKS" \
      --assay "$A" --k "$K" --out "$BIAS_MODEL"
  fi
else
  echo "[trail] reusing the supplied bias model: $BIAS_MODEL"
fi

# --- 2. call ----------------------------------------------------------------
ARGS=(--bam "$BAM" --fasta "$FASTA" --regions "$PEAKS" --bias-model "$BIAS_MODEL"
      --assay "$A" --out "$OUTDIR/footprints.bed")
[ -n "$SCALES" ] && ARGS+=(--scales "$SCALES")
[ -n "$MAX_REGIONS" ] && ARGS+=(--max-regions "$MAX_REGIONS")
[ -n "$ENTRY" ] && ARGS+=(--entry-logprob "$ENTRY")
[ -n "$MIN_CONF" ] && ARGS+=(--min-confidence "$MIN_CONF")
echo "[trail] calling footprints"
python3 -m trail.cli call "${ARGS[@]}"

echo "[trail] done: $(wc -l < "$OUTDIR/footprints.bed" | tr -d ' ') footprints -> $OUTDIR/footprints.bed"
# TRAIL also writes footprints.undetermined.bed — loci too shallow to call either
# way. That file is a result, not a leftover: it is the distinction between "no
# footprint here" and "not enough reads to tell", which none of the ported
# callers report.
