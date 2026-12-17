#!/usr/bin/env bash
# Cell Ranger fragment coordinates are already +4/−5. HINT --atac-seq applies
# that shift again and also selects the ATAC cleavage model. Invert the shift
# (fwd −4, rev +5), then the caller still runs --atac-seq.
#
# Trigger is the declared convention, not the file format:
#   pre_shifted=4/-5     Cell Ranger / already cut-centered (ATAC or scATAC)
#   scATAC and unset     same default (raw possorted BAM must pass 0)
#   pre_shifted=0        raw BAM — leave it; HINT applies +4/−5 itself
#   pre_shifted=4/-4     not this convention; the driver still refuses
#
# Writes:
#   hint_bam.plan    BAM path rgt-hint should read
#   hint_bam.action  UNSHIFT or SKIP
#   hint_tn5_unshift.state   source and output, so a second call does not shift twice
#
#   --dry-run prints UNSHIFT or SKIP and does not touch the BAM.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/assay.sh"
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; OUTDIR=""; ASSAY=""; PRE_SHIFTED=""; THREADS=8; DRY=0; PROFILE="hint"
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;;
    --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --profile) PROFILE="$2"; shift 2;;
    --dry-run) DRY=1; shift;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$BAM" ] && [ -n "$OUTDIR" ] || { echo "usage: --bam --outdir required" >&2; exit 2; }
mkdir -p "$OUTDIR"
resolve_inputs

MODE=$(assay_pre_shifted_mode "$PRE_SHIFTED") || exit $?
NORM=$(assay_norm "$ASSAY") || {
  echo "[$PROFILE] ERROR: assay ${ASSAY:-<empty>} is unresolved. DNASE was not assumed." >&2
  exit 2
}
case "$PROFILE" in
  hint|tobias) ;;
  *) echo "unknown --profile '$PROFILE' (hint|tobias)" >&2; exit 2;;
esac
TAG="$PROFILE"
WANT=0
if [ "$NORM" = SCATAC ] && [ "$MODE" = UNSET ]; then
  echo "[$TAG] scATAC: Cell Ranger fragment convention is +4/-5 already applied." >&2
  echo "[$TAG]         Pass --pre-shifted 0 if this is a raw possorted BAM." >&2
  WANT=1
elif [ "$MODE" = PRESHIFT45 ] && { [ "$NORM" = ATAC ] || [ "$NORM" = SCATAC ]; }; then
  WANT=1
elif [ "$PROFILE" = tobias ] && { [ "$NORM" = DEAMINASE ] || [ "$NORM" = PSEUDOCUTSITE ]; }; then
  # ATACorrect always adds +4/−5. Move edit-site coordinates back first so that
  # shift lands on the record (pipeline tobias_needs_tn5_unshift).
  echo "[$TAG] $NORM: reverse-shift so ATACorrect's +4/-5 lands on the edit." >&2
  WANT=1
fi

PLAN="$OUTDIR/hint_bam.plan"
ACTION="$OUTDIR/hint_bam.action"
STATE="$OUTDIR/hint_tn5_unshift.state"

if [ "$DRY" = 1 ]; then
  if [ "$WANT" = 1 ]; then echo UNSHIFT; else echo SKIP; fi
  exit 0
fi

if [ "$WANT" != 1 ]; then
  printf '%s\n' "$BAM" > "$PLAN"
  printf '%s\n' SKIP > "$ACTION"
  exit 0
fi

if [ -f "$STATE" ]; then
  source_saved=$(sed -n '1p' "$STATE")
  output_saved=$(sed -n '2p' "$STATE")
  if { [ "$BAM" = "$source_saved" ] || [ "$BAM" = "$output_saved" ]; } \
     && [ -n "$output_saved" ] && [ -f "$output_saved" ]; then
    echo "[$TAG] reusing reverse-shifted BAM: $output_saved"
    printf '%s\n' "$output_saved" > "$PLAN"
    printf '%s\n' UNSHIFT > "$ACTION"
    exit 0
  fi
fi

[ -f "$BAM" ] || { echo "[$TAG] ERROR: BAM not found: $BAM" >&2; exit 3; }
command -v samtools >/dev/null 2>&1 || { echo "[$TAG] ERROR: samtools is required to reverse-shift a Cell Ranger BAM" >&2; exit 3; }
command -v python3 >/dev/null 2>&1 || { echo "[$TAG] ERROR: python3 is required to reverse-shift a Cell Ranger BAM" >&2; exit 3; }

OUT="$OUTDIR/input_tn5_unshifted.bam"
TMP="$OUTDIR/input_tn5_unshifted.sort"
if [ "$PROFILE" = tobias ]; then
  echo "[$TAG] reverse-shift BAM (fwd -4, rev +5) then ATACorrect default +4/-5"
else
  echo "[$TAG] Cell Ranger +4/-5: reverse-shift BAM (fwd -4, rev +5) then --atac-seq"
fi
samtools view -h "$BAM" \
  | python3 "$HERE/unshift_tn5_bam.py" \
  | samtools sort -@ "$THREADS" -T "$TMP" -o "$OUT"
samtools index "$OUT"
printf '%s\n' "$BAM" > "$STATE"
printf '%s\n' "$OUT" >> "$STATE"
printf '%s\n' "$OUT" > "$PLAN"
printf '%s\n' UNSHIFT > "$ACTION"
echo "[$TAG] reverse-shifted BAM -> $OUT"
