#!/usr/bin/env bash
# Pick up whatever the prepare-inputs step produced.
#
# The registry hands every caller the ORIGINAL {bam} and {peaks} paths, because a
# template is expanded once before any step runs and cannot know what step 1 will
# do. So step 1 leaves pointer files in $OUTDIR and each driver reads them here.
#
# This is what makes the conversions in normalize_inputs.py actually reach the
# caller: without it, step 1 would faithfully convert a CRAM to BAM and step 2
# would go on using the CRAM.
#
# Contract — files written by _lib/run_prepare_inputs.sh into $OUTDIR:
#   bam.path          normalised, coordinate-sorted, indexed BAM
#   peaks.path        canonical 10-column narrowPeak, sorted, names harmonised
#   reference.path    writable indexed FASTA copy (read-only reference case)
#   pre_shifted.path  "4/-5" when the input already carried the Tn5 correction
#
# Each is optional. Absent means "the original was already fine" and the caller's
# own value stands.
#
# Usage, after arg parsing and mkdir -p "$OUTDIR":
#   source "$HERE/../_lib/resolve_inputs.sh"
#   resolve_inputs        # rewrites BAM/PEAKS/FASTA/PRE_SHIFTED in place

# shellcheck disable=SC2154   # BAM/PEAKS/... are the caller's variables by design

_rp_read() {  # _rp_read <file> -> path on stdout if it exists and is non-empty
  [ -f "$1" ] || return 1
  local v; v="$(head -1 "$1" | tr -d '[:space:]')"
  [ -n "$v" ] || return 1
  printf '%s' "$v"
}

resolve_inputs() {
  local d="${OUTDIR:-}" v
  [ -n "$d" ] || return 0

  if v="$(_rp_read "$d/bam.path")" && [ -f "$v" ] && [ "${BAM:-}" != "$v" ]; then
    echo "[resolve-inputs] using prepared BAM: $v"
    BAM="$v"
  fi

  # Only take prepared peaks if the caller actually uses peaks. A driver that
  # never set PEAKS should not suddenly acquire them.
  if [ -n "${PEAKS+x}" ] && v="$(_rp_read "$d/peaks.path")" && [ -f "$v" ] \
     && [ "${PEAKS:-}" != "$v" ]; then
    echo "[resolve-inputs] using prepared peaks: $v"
    PEAKS="$v"
  fi

  # A read-only reference gets indexed as a copy; several callers need the .fai
  # beside the FASTA, so they must be pointed at the copy.
  # The three names drivers give the reference (--ref-fasta / --genome-fasta).
  for _fv in FASTA GENOME_FASTA REF_FASTA REF; do
    if [ -n "${!_fv+x}" ] && v="$(_rp_read "$d/reference.path")" && [ -f "$v" ] \
       && [ "${!_fv:-}" != "$v" ] && [ -n "${!_fv:-}" ]; then
      echo "[resolve-inputs] using indexed reference copy: $v"
      printf -v "$_fv" '%s' "$v"
    fi
  done

  # Never override an explicit --pre-shifted: the user stating what their data
  # carries beats anything inferred from the file format. Unset, empty, and an
  # unexpanded "{placeholder}" all count as "not stated".
  if [ -n "${PRE_SHIFTED+x}" ]; then
    local _stated=1
    case "${PRE_SHIFTED:-}" in ""|"{"*) _stated=0;; esac
    if [ "$_stated" -eq 0 ] && v="$(_rp_read "$d/pre_shifted.path")"; then
      echo "[resolve-inputs] input is pre-shifted ($v) — no further cut correction"
      PRE_SHIFTED="$v"
    fi
  fi
}
