#!/usr/bin/env bash
# Shared train/test chromosome-split resolution for the supervised callers
# (BinDNase, MILLIPEDE), which must hold out chromosomes to avoid leakage.
#
# The genome-scale defaults (train chr1..chr16 / test chr17..chr22,chrX) are right for
# real hg38 data but silently produce an empty train or test set on any dataset that
# does not straddle that exact split — small fixtures, single-chromosome extracts, or
# non-human assemblies. This resolves the split against the chromosomes actually
# present, so those cases fail loudly or fall back sensibly instead of yielding an
# empty matrix that only errors later in the model step.
#
# Usage:
#   source "$DRIVERS_DIR/_lib/chrom_split.sh"
#   resolve_chrom_split "$PEAKS" "$TRAIN_CHROMS" "$TEST_CHROMS"
#   TRAIN_CHROMS="$RESOLVED_TRAIN_CHROMS"; TEST_CHROMS="$RESOLVED_TEST_CHROMS"

# Unsubstituted "{placeholder}" values (a registry template the caller never filled
# in) are treated as unset so the driver default applies.
chrom_split_unset() {
  case "${1:-}" in ""|"{"*) return 0;; *) return 1;; esac
}

# resolve_chrom_split <peaks_bed> <train_csv> <test_csv>
# Sets RESOLVED_TRAIN_CHROMS / RESOLVED_TEST_CHROMS. Exits 2 when no split is possible.
resolve_chrom_split() {
  local peaks="$1" train="$2" test="$3"
  RESOLVED_TRAIN_CHROMS="$train"
  RESOLVED_TEST_CHROMS="$test"

  [ -f "$peaks" ] || return 0   # nothing to check against; keep as configured

  local observed
  observed=$(cut -f1 "$peaks" 2>/dev/null | grep -v '^#' | sort -u -V | tr '\n' ' ')
  [ -n "$observed" ] || return 0

  local n_obs train_hit=0 test_hit=0 c
  n_obs=$(echo "$observed" | wc -w | tr -d ' ')
  for c in $observed; do
    case ",$train," in *",$c,"*) train_hit=$((train_hit + 1));; esac
    case ",$test,"  in *",$c,"*) test_hit=$((test_hit + 1));;  esac
  done

  # Configured split covers the data on both sides — nothing to do.
  if [ "$train_hit" -gt 0 ] && [ "$test_hit" -gt 0 ]; then
    return 0
  fi

  if [ "$n_obs" -lt 2 ]; then
    echo "[chrom-split] ERROR: peaks span only $n_obs chromosome ($observed)." >&2
    echo "[chrom-split] Supervised callers hold out chromosomes, so at least 2 are" >&2
    echo "[chrom-split] required. Provide data on more chromosomes, or pass explicit" >&2
    echo "[chrom-split] --train-chroms/--test-chroms that match your data." >&2
    return 2
  fi

  # Permissive fallback: hold out the last observed chromosome for testing.
  local last first_part
  last=$(echo "$observed" | awk '{print $NF}')
  first_part=$(echo "$observed" | awk '{for (i=1;i<NF;i++) printf "%s%s", $i, (i<NF-1?",":"")}')
  RESOLVED_TRAIN_CHROMS="$first_part"
  RESOLVED_TEST_CHROMS="$last"
  echo "[chrom-split] configured split does not cover the data (chroms: $observed)."
  echo "[chrom-split] falling back to train=$RESOLVED_TRAIN_CHROMS test=$RESOLVED_TEST_CHROMS"
  return 0
}
