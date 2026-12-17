#!/usr/bin/env bash
# MILLIPEDE MODEL phase — runs in the millipede image.
# For each TF with prep data, calls millipede_driver.R via the image's `millipede`
# launcher. Pipeline defaults: unsupervised + M2 (Luo & Hartemink 2013).
# Pass --mode supervised --bin-type M5 for the ChIP hold-out glm.
#
# NOTE: invoke through the image's `millipede` launcher (sources MILLIPEDE R), not
# bare `Rscript`.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

TFS=""; CELLTYPE="sample"; OUTDIR=""; BIN_TYPE="M2"; MODE="unsupervised"; LAUNCHER="millipede"
while [ $# -gt 0 ]; do
  case "$1" in
    --tfs) TFS="$2"; shift 2;; --celltype) CELLTYPE="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;; --bin-type) BIN_TYPE="$2"; shift 2;;
    --mode) MODE="$2"; shift 2;; --launcher) LAUNCHER="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$TFS" ] && [ -n "$OUTDIR" ] || { echo "usage: --tfs --outdir required" >&2; exit 2; }
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
command -v "$LAUNCHER" >/dev/null 2>&1 || { echo "millipede launcher '$LAUNCHER' not found in image — set --launcher" >&2; exit 3; }
DATA="$OUTDIR/data"; MODEL="$OUTDIR/model"; mkdir -p "$MODEL"

IFS=',' read -ra TF_ARR <<< "$TFS"
DONE=""
for TF in "${TF_ARR[@]}"; do
  TF="$(echo "$TF" | xargs)"; [ -n "$TF" ] || continue
  P="$DATA/${CELLTYPE}.${TF}"
  ok=0
  if [ "$MODE" = "supervised" ]; then
    ok=1
    for f in train.matrix test.matrix train.pwm_scores test.pwm_scores train.labels test.labels; do
      [ -s "${P}.${f}" ] || ok=0
    done
  else
    # unsupervised: prefer *.all.*; legacy train+test concat still accepted by the driver
    if [ -s "${P}.all.matrix" ] || { [ -s "${P}.train.matrix" ] && [ -s "${P}.test.matrix" ]; }; then
      ok=1
    fi
  fi
  [ "$ok" = 1 ] || { echo "[$TF] prep data incomplete for mode=$MODE — skipping model" >&2; continue; }
  echo "[$TF] model+predict (millipede, bin=$BIN_TYPE, mode=$MODE)"
  if "$LAUNCHER" "$HERE/millipede_driver.R" "$DATA" "$CELLTYPE" "$TF" "$MODEL" "$BIN_TYPE" "$MODE"; then
    DONE="${DONE:+$DONE,}$TF"
  else
    echo "[$TF] MILLIPEDE failed — skipping" >&2
  fi
done
[ -n "$DONE" ] || { echo "no TF completed" >&2; exit 4; }
echo "[millipede-model] done TFs: $DONE -> $MODEL"
