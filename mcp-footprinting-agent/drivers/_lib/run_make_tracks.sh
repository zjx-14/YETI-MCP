#!/usr/bin/env bash
# Build a genome-browser bundle for a finished run. Runs in biotools.
#
# What a footprint call needs to be looked at, rather than counted:
#
#   cutsites.bw        1bp insertion-site density. This is the track the calls are
#                      made from, so it is the one that shows whether a call sits
#                      on a real depletion. Built with `bedtools genomecov -5`
#                      from the BAM named by assay_bam.path when that pointer
#                      exists. Without it the script keeps --bam and records
#                      correction_state=not_recorded. The filename is not used.
#   coverage.bw        ordinary read depth, for context.
#   footprints.bed.gz  + .tbi, so IGV loads it indexed rather than in memory.
#   peaks.bed.gz       + .tbi, the regions the caller was given.
#   igv_session.xml    opens all of the above at once, already grouped and
#                      coloured — File > Open Session.
#
# genomecov rather than deeptools bamCoverage: bamCoverage --binSize 1 allocates
# a bin per genome base (~3.1e9 on hg38) whatever the read count, and does not
# finish. genomecov emits only intervals with signal — 12s and 6.6MB for a 2.1M
# read library.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

OUTDIR=""; BAM=""; PEAKS=""; FOOTPRINTS=""; GENOME=""; THREADS=4; COVERAGE=1
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;; --bam) BAM="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;; --footprints) FOOTPRINTS="$2"; shift 2;;
    --genome) GENOME="$2"; shift 2;; --threads) THREADS="$2"; shift 2;;
    --no-coverage) COVERAGE=0; shift;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
for v in BAM PEAKS FOOTPRINTS GENOME; do case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac; done
if [ -z "$GENOME" ]; then
  echo "[tracks] ERROR: --genome is required. hg38 was not assumed." >&2
  echo "[tracks] Ask for hg38, hg19, mm39, or mm10." >&2
  exit 2
fi
source "$HERE/resolve_inputs.sh"; resolve_inputs

TR="$OUTDIR/tracks"; mkdir -p "$TR"
FP="${FOOTPRINTS:-$OUTDIR/footprints.bed}"

# assay_bam.path is a prep pointer, not a filename guess. Without it, --bam
# stays the input and the track is not labeled as corrected.
BAM_SOURCE="argument"
CORRECTION="not_recorded"
TRACK_CUT_NAME="5-prime ends (correction not recorded)"
if [ -s "$OUTDIR/assay_bam.path" ]; then
  BAM="$(head -1 "$OUTDIR/assay_bam.path")"
  BAM_SOURCE="assay_bam.path"
  CORRECTION="prep_pointer"
  TRACK_CUT_NAME="Cut sites (1bp)"
  echo "[tracks] using the BAM named by assay_bam.path: $BAM"
fi
printf '%s\n' \
  "bam_source=$BAM_SOURCE" \
  "bam_path=$BAM" \
  "correction_state=$CORRECTION" \
  "filename_not_used=1" \
  > "$TR/bam_provenance.txt"

TRACKS=()   # "path|name|type|colour"

# --- signal ---------------------------------------------------------------
if [ -n "$BAM" ] && [ -s "$BAM" ]; then
  [ -f "${BAM}.bai" ] || samtools index "$BAM" 2>/dev/null || true
  SIZES="$TR/chrom.sizes"
  samtools view -H "$BAM" | awk '/^@SQ/{sn="";ln=""; for(i=2;i<=NF;i++){
      if($i ~ /^SN:/) sn=substr($i,4); if($i ~ /^LN:/) ln=substr($i,4)}
      if(sn!="" && ln!="") print sn"\t"ln}' > "$SIZES"

  echo "[tracks] cut-site track (bedtools genomecov -5)"
  if bedtools genomecov -5 -bg -ibam "$BAM" 2>/dev/null | sort -k1,1 -k2,2n > "$TR/cutsites.bedGraph" \
     && [ -s "$TR/cutsites.bedGraph" ] \
     && bedGraphToBigWig "$TR/cutsites.bedGraph" "$SIZES" "$TR/cutsites.bw" 2>/dev/null; then
    TRACKS+=("$TR/cutsites.bw|$TRACK_CUT_NAME|bigwig|0,114,178")
    rm -f "$TR/cutsites.bedGraph"
  else
    echo "[tracks] WARNING: cut-site track failed" >&2
  fi

  if [ "$COVERAGE" -eq 1 ]; then
    echo "[tracks] read-depth track"
    if bedtools genomecov -bg -ibam "$BAM" 2>/dev/null | sort -k1,1 -k2,2n > "$TR/coverage.bedGraph" \
       && [ -s "$TR/coverage.bedGraph" ] \
       && bedGraphToBigWig "$TR/coverage.bedGraph" "$SIZES" "$TR/coverage.bw" 2>/dev/null; then
      TRACKS+=("$TR/coverage.bw|Read depth|bigwig|150,150,150")
      rm -f "$TR/coverage.bedGraph"
    fi
  fi
fi

# --- intervals ------------------------------------------------------------
bgz() {  # bgz <src> <dest-basename> <track name> <rgb>
  [ -s "$1" ] || return 0
  local dst="$TR/$2.bed.gz"
  sort -k1,1 -k2,2n "$1" | cut -f1-6 | bgzip -c > "$dst"
  if tabix -p bed -f "$dst" 2>/dev/null; then
    TRACKS+=("$dst|$3|bed|$4")
    echo "[tracks] $3 -> $dst"
  else
    echo "[tracks] WARNING: tabix failed for $3" >&2
  fi
}
bgz "$FP" "footprints" "Footprints" "213,94,0"
[ -n "$PEAKS" ] && bgz "$PEAKS" "peaks" "Peaks" "86,180,233"

if [ "${#TRACKS[@]}" -eq 0 ]; then
  echo "[tracks] nothing to build — no BAM signal and no intervals" >&2
  exit 0
fi

# --- IGV session ----------------------------------------------------------
# Relative paths, so the whole directory can be copied or downloaded and still
# open. IGV resolves them against the session file's own location.
SESSION="$TR/igv_session.xml"
{
  printf '<?xml version="1.0" encoding="UTF-8"?>\n'
  printf '<Session genome="%s" version="8">\n' "$GENOME"
  printf '  <Resources>\n'
  for t in "${TRACKS[@]}"; do
    printf '    <Resource path="%s"/>\n' "$(basename "${t%%|*}")"
  done
  printf '  </Resources>\n  <Panel name="DataPanel">\n'
  for t in "${TRACKS[@]}"; do
    IFS='|' read -r path name typ rgb <<< "$t"
    b="$(basename "$path")"
    if [ "$typ" = "bigwig" ]; then
      printf '    <Track id="%s" name="%s" color="%s" autoScale="true" height="60" renderer="BAR_CHART" windowFunction="mean"/>\n' \
        "$b" "$name" "$rgb"
    else
      printf '    <Track id="%s" name="%s" color="%s" height="30" displayMode="EXPANDED"/>\n' \
        "$b" "$name" "$rgb"
    fi
  done
  printf '  </Panel>\n</Session>\n'
} > "$SESSION"

python3 - "$TR/tracks.json" "$SESSION" "${TRACKS[@]}" <<'PY'
import json, sys
out, session, items = sys.argv[1], sys.argv[2], sys.argv[3:]
tracks = []
for it in items:
    path, name, typ, rgb = it.split("|")
    tracks.append({"path": path, "name": name, "type": typ, "color": rgb})
json.dump({"igv_session": session, "genome_note":
           "IGV must have this genome loaded; the session names it but does not ship it.",
           "tracks": tracks}, open(out, "w"), indent=2)
PY

echo "[tracks] ${#TRACKS[@]} track(s) -> $SESSION"
echo "[tracks] open in IGV: File > Open Session > $SESSION"
