#!/usr/bin/env bash
# Assay-aware cut-site normalization, shared by every footprint driver.
#
# WHY THIS EXISTS
# ---------------
# A footprint caller reconstructs protein-DNA occupancy from the *cut / insertion
# site* of each read. Where that site sits relative to the alignment is a property
# of the ASSAY, not of the caller:
#
#   DNase-seq   DNase I nicks the DNA and the 5'-most aligned base IS the cut
#               site. No correction.
#
#   ATAC-seq    Tn5 binds as a dimer and inserts the two adapters 9 bp apart, so
#   scATAC      the 5' ends of the two reads straddle the centre of the binding
#   deaminase   event by 4 bp on either side.
#               ACCESS / deaminase libraries are ALSO Tn5-tagmented, so their
#               reads carry the same 9 bp stagger — the deaminase edits are a
#               separate signal channel that only ACCESS-ATAC itself reads. For
#               every cut-site-based caller, deaminase reads behave like ATAC.
#
#   pseudo-     A record whose coordinate IS ALREADY the signal position, e.g. a
#   cutsite     deaminase BAM/BED rewritten so each edit site became a synthetic
#               "cut". There is no alignment left to correct: shifting it by 4 bp
#               would move the signal off the base that was actually measured.
#               Distinct from a raw deaminase BAM — do not conflate the two.
#
#   pre-shifted A Tn5 library whose reads were ALREADY moved upstream (deeptools
#               `alignmentSieve --ATACshift`, an ArchR/scPrinter-convention
#               fragment file, ...). Nothing in a BAM records that this happened,
#               so the drivers cannot detect it — the caller declares it with
#               --pre-shifted. Shifting again from scratch would give +8.
#
#               --pre-shifted takes the CONVENTION that was already applied, not
#               a yes/no, because the two in circulation do not agree:
#                 4/-5  what the standard ATAC pipelines emit. This is also our
#                       target, so nothing is left to do.
#                 4/-4  PRINT/scPrinter's internal convention. One base past our
#                       target on the minus strand, so we owe it -1.
#
#               ASSUMPTION, and it is worth knowing: the residuals above assume
#               the upstream shift was applied as an INTERVAL trim -- deeptools
#               `alignmentSieve --ATACshift`, i.e. `--shift 4 -5 5 -4`, which
#               leaves a 4/-5 BAM with reference_end = e-4. A tool that instead
#               shifted whole-read POS by a literal +4/-5 leaves reference_end =
#               e-5, one base further, and would need +1 rather than 0. The
#               interval form is what the standard ATAC pipelines and CellRanger
#               emit, so it is the default; if your upstream did the other thing,
#               pass the raw BAM and let us do the shift instead.
#
# Consequently a caller designed for DNase-seq must have the Tn5 correction
# APPLIED when it is handed ATAC/scATAC/deaminase reads, and a caller designed for
# ATAC-seq must have its built-in Tn5 correction TURNED OFF for DNase-seq. Both
# directions route through this file so they cannot drift apart.
#
# THE TARGET CONVENTION: +4/-5
# ----------------------------
# We target the standard +4/-5 insertion coordinates throughout:
#
#     + strand insertion = reference_start + 4
#     - strand insertion = reference_end   - 5
#
# These are the same two numbers CellRanger-ATAC, ArchR and the ATAC pipelines
# write into a fragment file, and the same ones footprint-tools already encodes
# as its ATAC --bam_offset "4,-5".
#
# Beware the arithmetic: reference_end is EXCLUSIVE, so the - strand 5'-most
# ALIGNED BASE is at reference_end - 1, and landing on reference_end - 5 is an
# offset of -4 from it. The tables below are written as offsets on the aligned
# base, so the minus column reads -4 while the convention is still +4/-5. Same
# base, different origin — do not "fix" the -4 into a -5.
#
# NOT +4/-4. PRINT/scPrinter converts its input from +4/-5 to +4/-4 internally
# because +4/-4 sits closer to models of Tn5 sequence bias; that conversion is
# scPrinter's own business and must not be duplicated out here.
#
#   assay_cut_offsets   offsets on the strand-specific 5'-most ALIGNED BASE:
#                         plus_cut  = reference_start + P
#                         minus_cut = (reference_end - 1) + M
#                       Tn5 -> "4 -4"   DNase -> "0 0"
#                       Shifting a whole alignment's POS by the same numbers puts
#                       both 5' ends on exactly these bases, which is why
#                       tn5_shift_bam.py can move POS alone.
#
#   assay_bam_offset    footprint-tools' --bam_offset, which is applied to the raw
#                       half-open interval and yields the cut directly, so it folds
#                       the -1 for "last aligned base" into the second number:
#                         plus_cut = start + o1 ; minus_cut = end + o2
#                       Tn5 -> "4,-5"   DNase -> "0,-1"
#
#   assay_bed_shift     shift for a stranded BED/compact record, applied to
#                       whichever column holds that strand's 5' base:
#                         + strand -> start += S ;  - strand -> end += E
#                       Tn5 -> "4 -4"   DNase -> "0 0"
#                       (Half-open BED: the - strand cut is end-1, so moving end
#                       by -4 moves the cut by -4. Do NOT use -5 here.)

# Normalize any assay spelling to
#   DNASE | ATAC | SCATAC | DEAMINASE | PSEUDOCUTSITE | PRESHIFT45 | PRESHIFT44.
# Accepts the registry tokens (DNase, ATAC, scATAC, deaminase), the registry
# labels (DNase-seq, ATAC-seq), and an unsubstituted "{assay}" placeholder.
assay_norm() {
  local a
  a=$(printf '%s' "${1:-}" | tr '[:lower:]' '[:upper:]' | tr -d ' _-')
  case "$a" in
    ""|"{"*)
      echo UNRESOLVED
      return 1
      ;;
    # Already shifted upstream; the suffix says which convention (assay_resolve).
    *PRESHIFT45*)                                echo PRESHIFT45 ;;
    *PRESHIFT44*|*PRESHIFTED*)                   echo PRESHIFT44 ;;
    # Already-positioned signal: never shifted. Tested first because some
    # spellings ("deaminase pseudo-cutsite") also match the deaminase markers.
    *PSEUDOCUTSITE*|*PSEUDOCUT*)                 echo PSEUDOCUTSITE ;;
    # ACCESS-ATAC contains "ATAC", so deaminase must be tested before ATAC.
    *DEAMINASE*|*ACCESS*|*DDDA*)                 echo DEAMINASE ;;
    # scATAC is its own value only so assay_resolve can default it to the
    # CellRanger convention; it is Tn5 and shifts exactly like ATAC.
    *SCATAC*|*SINGLECELLATAC*)                   echo SCATAC ;;
    *ATAC*)                                      echo ATAC ;;
    *DNASE*)                                     echo DNASE ;;
    *)
      echo UNRESOLVED
      return 1
      ;;
  esac
}

# True when the library was built by Tn5 tagmentation and needs the 9 bp stagger
# correction.
assay_is_tn5() {
  local norm
  norm=$(assay_norm "${1:-}") || return 2
  case "$norm" in ATAC|SCATAC|DEAMINASE) return 0 ;; *) return 1 ;; esac
}

# Parse --pre-shifted into NONE | PRESHIFT45 | PRESHIFT44. Tolerates an
# unsubstituted "{pre_shifted}" placeholder, which means "not set".
# Bare truthy values mean the classic 4/-5 convention, since that is what the
# standard ATAC pipelines emit and therefore what a user almost always has.
assay_pre_shifted_mode() {
  local v
  v=$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]' | tr -d ' ')
  case "$v" in
    ""|"{"*)                       echo UNSET ;;
    0|no|n|false|off|none|raw)     echo NONE ;;
    "4/-4"|"4,-4"|"4:-4"|44|"+4/-4") echo PRESHIFT44 ;;
    "4/-5"|"4,-5"|"4:-5"|45|"+4/-5") echo PRESHIFT45 ;;
    1|true|yes|y|on)                 echo PRESHIFT45 ;;
    *)
      echo UNRESOLVED
      echo "[assay] ERROR: --pre-shifted '${1:-<empty>}' is unresolved. 4/-5 was not assumed." >&2
      return 2
      ;;
  esac
}

# True when --pre-shifted declared an actual shift (not "unset", not "raw/0").
assay_pre_shifted() {
  local mode
  mode=$(assay_pre_shifted_mode "${1:-}") || return 2
  case "$mode" in PRESHIFT44|PRESHIFT45) return 0 ;; *) return 1 ;; esac
}

# Fold --assay and --pre-shifted into the single assay token the driver should
# use. Call this ONCE, right after argument parsing, then treat the result as the
# assay: PRESHIFTED is not Tn5, so every helper below becomes a no-op.
#
# This is only correct for callers that would otherwise apply the shift
# THEMSELVES. A caller whose own mode shifts internally cannot be told "use the
# Tn5 bias model but skip the shift". HINT --atac-seq and TOBIAS ATACorrect
# (0.17.3 has no --read-shift) invert a Cell Ranger +4/-5 BAM first, then let
# the tool apply +4/-5 itself. msCentipede keeps --protocol ATAC_seq and sets
# MSCENTIPEDE_ATAC_* to 0/0. assay_reject_pre_shifted remains for conventions
# those paths do not cover (for example 4/-4).
assay_resolve() {
  local assay="${1:-}" pre="${2:-}" mode norm
  mode=$(assay_pre_shifted_mode "$pre") || return $?
  norm=$(assay_norm "$assay") || {
    echo "[assay] ERROR: assay ${assay:-<empty>} is unresolved. DNASE was not assumed." >&2
    return 2
  }
  if assay_pre_shifted "$pre" && assay_is_tn5 "$assay"; then
    echo "$mode"; return 0
  fi
  # scATAC defaults to "already shifted": CellRanger-ATAC emits fragments that
  # have had the classic +4/-5 applied, and that is the usual scATAC input.
  # WARNING: CellRanger's possorted BAM is NOT shifted. If you are feeding a raw
  # BAM rather than something derived from fragments.tsv.gz, override with
  # --pre-shifted 0 (prepare_run extra={"pre_shifted": "0"}).
  # Only when the caller said NOTHING. An explicit --pre-shifted 0 means "raw BAM"
  # and must win over the scATAC default.
  if [ "$mode" = UNSET ] && [ "$norm" = SCATAC ]; then
    echo "[assay] scATAC: assuming the +4/-5 correction was already applied" >&2
    echo "[assay]         (CellRanger fragment convention). Pass --pre-shifted 0" >&2
    echo "[assay]         if this is a raw, unshifted BAM." >&2
    echo PRESHIFT45; return 0
  fi
  echo "$norm"
}

# True only when --pre-shifted was given EXPLICITLY, as opposed to the implicit
# scATAC default. Callers that must refuse a pre-shifted input distinguish the
# two: an explicit declaration is an error, the scATAC default is a warning.
assay_pre_shifted_explicit() {
  assay_pre_shifted "${1:-}"
}

# For callers whose Tn5 correction is welded into a mode flag. $1 = tool tag,
# $2 = raw assay, $3 = pre_shifted, $4 = the flag that cannot be split.
assay_reject_pre_shifted() {
  local tag="$1" assay="$2" pre="$3" flag="${4:-its ATAC mode}" norm shifted
  norm=$(assay_norm "$assay") || {
    echo "[$tag] ERROR: assay ${assay:-<empty>} is unresolved. DNASE was not assumed." >&2
    return 2
  }
  assay_pre_shifted "$pre"
  shifted=$?
  if [ "$shifted" -eq 2 ]; then
    echo "[$tag] ERROR: --pre-shifted is unresolved. 4/-5 was not assumed." >&2
    return 2
  fi
  if [ "$shifted" -ne 0 ]; then
    # Not declared explicitly — but scATAC defaults to pre-shifted, and this
    # caller would shift again on top. Warn loudly rather than fail, since the
    # user may well be handing us a raw CellRanger BAM.
    if [ "$norm" = SCATAC ]; then
      echo "[$tag] WARNING: scATAC input is ASSUMED pre-shifted (+4/-5), but $tag applies" >&2
      echo "[$tag]          its own Tn5 shift inside $flag and cannot be told to skip it." >&2
      echo "[$tag]          If your BAM came from fragments.tsv.gz it is now double-shifted;" >&2
      echo "[$tag]          re-run with the raw BAM. If it IS raw, this is correct." >&2
    fi
    return 0
  fi
  assay_is_tn5 "$assay" || return 0
  echo "[$tag] ERROR: --pre-shifted was set, but $tag applies the Tn5 shift inside $flag" >&2
  echo "[$tag] and offers no way to disable it while keeping the Tn5 bias model." >&2
  echo "[$tag] Selecting the DNase mode instead would drop that bias model, so neither" >&2
  echo "[$tag] option is correct. Re-run with the ORIGINAL, unshifted BAM and no" >&2
  echo "[$tag] --pre-shifted flag; $tag will do the shift itself." >&2
  return 3
}

# Shift already present in the BAM, for a caller that does delta = target − declared.
# ChromBPNet -d ATAC targets +4/−4. Declaring 0/0 makes it add +4/−4 again.
# Cell Ranger fragments already carry +4/−5, so that is what gets declared.
# Empty output means "not pre-shifted; let the caller estimate".
assay_declared_cut_shift() {
  local norm
  norm=$(assay_norm "${1:-}") || return 1
  case "$norm" in
    PRESHIFT45) echo "4 -5" ;;
    PRESHIFT44) echo "4 -4" ;;
  esac
}

# "<plus> <minus>" offsets on the 5'-most aligned base (see header). The minus
# column is -4 because the aligned base is reference_end-1 and the +4/-5 target
# is reference_end-5. PRESHIFT45 is already on target; PRESHIFT44 arrived one
# base past it and is walked back. These are residuals to APPLY, not the
# already-present shift ChromBPNet declares (assay_declared_cut_shift).
assay_cut_offsets() {
  local norm
  norm=$(assay_norm "${1:-}") || return 1
  case "$norm" in
    ATAC|SCATAC|DEAMINASE) echo "4 -4" ;;
    PRESHIFT45)            echo "0 0" ;;
    PRESHIFT44)            echo "0 -1" ;;
    DNASE|PSEUDOCUTSITE)   echo "0 0" ;;
    *)                     return 1 ;;
  esac
}

# footprint-tools style --bam_offset "<start>,<end>" (see header). This one is
# applied to the RAW half-open interval and yields the cut directly, so the
# "last aligned base" -1 is folded into the second number.
assay_bam_offset() {
  local norm
  norm=$(assay_norm "${1:-}") || return 1
  case "$norm" in
    ATAC|SCATAC|DEAMINASE) echo "4,-5" ;;
    PRESHIFT45)            echo "0,-1" ;;
    PRESHIFT44)            echo "0,-2" ;;
    DNASE|PSEUDOCUTSITE)   echo "0,-1" ;;
    *)                     return 1 ;;
  esac
}

# "<plus_start_shift> <minus_end_shift>" for a stranded interval (see header).
assay_bed_shift() {
  local norm
  norm=$(assay_norm "${1:-}") || return 1
  case "$norm" in
    ATAC|SCATAC|DEAMINASE) echo "4 -4" ;;
    PRESHIFT45)            echo "0 0" ;;
    PRESHIFT44)            echo "0 -1" ;;
    DNASE|PSEUDOCUTSITE)   echo "0 0" ;;
    *)                     return 1 ;;
  esac
}

# One line on stderr recording what was done, so a run log always says which
# correction was in force. $1 = tool tag, $2 = assay, $3 = what the tool assumes.
assay_report() {
  local tag="$1" assay="$2" designed="${3:-}" norm
  norm=$(assay_norm "$assay") || {
    echo "[$tag] ERROR: assay ${assay:-<empty>} is unresolved. DNASE was not assumed." >&2
    return 2
  }
  if assay_is_tn5 "$assay"; then
    echo "[$tag] assay=$norm (Tn5): applying the +4/-5 insertion-site correction${designed:+ (this caller assumes $designed)}" >&2
  elif [ "$norm" = PRESHIFT45 ]; then
    echo "[$tag] assay=$norm: reads already at +4/-5 (our target), nothing to do${designed:+ (this caller assumes $designed)}" >&2
  elif [ "$norm" = PRESHIFT44 ]; then
    echo "[$tag] assay=$norm: reads arrived at scPrinter's +4/-4; walking the minus strand back -1 to +4/-5${designed:+ (this caller assumes $designed)}" >&2
  elif [ "$norm" = PSEUDOCUTSITE ]; then
    echo "[$tag] assay=$norm: the record coordinate is already the signal, no shift${designed:+ (this caller assumes $designed)}" >&2
  else
    echo "[$tag] assay=$norm: 5' aligned base is the cut site, no shift${designed:+ (this caller assumes $designed)}" >&2
  fi
}

# Shift a stranded interval file: reads $1 -> writes $2, strand in column $4.
# Records that would collapse or run off the contig start are dropped and counted,
# so a silent loss of reads can never pass unnoticed. Column 2 = start (the +
# strand 5' base), column 3 = end.
assay_shift_stranded() {
  local in="$1" out="$2" assay="$3" strand_col="${4:-6}" sh
  sh=$(assay_bed_shift "$assay") || return 1
  local sS=${sh% *} sE=${sh#* }
  if [ "$sS" = "0" ] && [ "$sE" = "0" ]; then
    cp -f "$in" "$out"; return 0
  fi
  awk -v sS="$sS" -v sE="$sE" -v sc="$strand_col" -v OFS='\t' '
    # Minus strand is spelled "-" in BED and "R" in the DNase2TF compact format.
    { if ($sc == "-" || $sc == "R") { $3 = $3 + sE } else { $2 = $2 + sS }
      if ($2 < 0 || $3 < $2) { dropped++; next }
      print }
    END { if (dropped > 0)
            printf "[assay] dropped %d read(s) that collapsed under the shift\n", dropped > "/dev/stderr" }
  ' "$in" > "$out"
}
