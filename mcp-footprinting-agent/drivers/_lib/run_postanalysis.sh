#!/usr/bin/env bash
# Post-analysis of a finished footprint call. Runs in biotools.
#
# footprints.bed alone does not tell you whether a run worked. These are the
# checks that do, and biotools already carries every tool they need — deeptools,
# bedtools, the UCSC converters, MEME/FIMO — so none of it costs a new image.
#
#   1. AGGREGATE CUT PROFILE. The one plot that shows a footprint caller did its
#      job: insertion density around called footprint centres should dip in the
#      middle and rise on the flanks. A flat profile means the calls are not
#      footprints, whatever the score column says. Built with --Offset 1 so the
#      track counts CUT SITES rather than read coverage — read coverage smears
#      the very depletion being looked for across the whole fragment.
#
#   2. FRACTION IN PEAKS. Footprints outside accessible chromatin are usually an
#      artefact. Genome-wide callers (Neph) legitimately produce them; a
#      peak-driven caller should not.
#
#   3. WIDTH DISTRIBUTION. TF footprints are ~10-30bp. A median near 150 means
#      nucleosomes are being called, which is the failure the TRAIL work traced
#      to a geometric duration model.
#
#   4. MOTIF CONTENT (optional, --motif-db). A footprint should sit on a motif.
#
#   5. bgzip + tabix, so the result loads in a browser without further work.
#
# Nothing here modifies footprints.bed.
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"

OUTDIR=""; BAM=""; FOOTPRINTS=""; PEAKS=""; MOTIF_DB=""; FASTA=""; ASSAY=""
THREADS=4; FLANK=200; MAX_SITES=5000
while [ $# -gt 0 ]; do
  case "$1" in
    --outdir) OUTDIR="$2"; shift 2;; --bam) BAM="$2"; shift 2;;
    --footprints) FOOTPRINTS="$2"; shift 2;; --peaks) PEAKS="$2"; shift 2;;
    --motif-db) MOTIF_DB="$2"; shift 2;; --genome-fasta) FASTA="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;; --flank) FLANK="$2"; shift 2;;
    --max-sites) MAX_SITES="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
source "$HERE/assay.sh"
ASSAY_NORM="$(assay_norm "$ASSAY")" || {
  echo "[post] ERROR: assay ${ASSAY:-<empty>} is unresolved. DNASE was not assumed." >&2
  exit 2
}
[ -n "$OUTDIR" ] || { echo "usage: --outdir required" >&2; exit 2; }
for v in BAM PEAKS MOTIF_DB FASTA; do case "${!v}" in "{"*) printf -v "$v" '%s' "";; esac; done
source "$HERE/resolve_inputs.sh"; resolve_inputs

FP="${FOOTPRINTS:-$OUTDIR/footprints.bed}"
case "$FP" in "{"*) FP="$OUTDIR/footprints.bed";; esac
[ -s "$FP" ] || { echo "[post] no footprints at $FP — nothing to analyse" >&2; exit 0; }

# Prefer the assay-corrected BAM: a cut profile built from uncorrected Tn5 reads
# is displaced by 4bp on each strand, which blurs exactly the dip being measured.
if [ -s "$OUTDIR/assay_bam.path" ]; then
  BAM="$(head -1 "$OUTDIR/assay_bam.path")"
  echo "[post] using the assay-corrected BAM for the cut profile"
fi

AN="$OUTDIR/postanalysis"; mkdir -p "$AN"
STATS="$AN/stats.json"
N=$(wc -l < "$FP" | tr -d ' ')
echo "[post] $N footprints"

# --- 3. width distribution -------------------------------------------------
read -r MEDW MEANW MINW MAXW TOTBP <<EOF
$(awk '{w=$3-$2; s+=w; a[NR]=w} END{
   if(NR==0){print 0,0,0,0,0; exit}
   asort(a); m=(NR%2)?a[(NR+1)/2]:int((a[NR/2]+a[NR/2+1])/2)
   mn=a[1]; mx=a[NR]; printf "%d %.1f %d %d %d", m, s/NR, mn, mx, s}' "$FP" 2>/dev/null \
 || awk '{w=$3-$2;s+=w;print w}' "$FP" | sort -n | awk -v t=0 '{a[NR]=$1;s+=$1}END{
   m=(NR%2)?a[(NR+1)/2]:int((a[NR/2]+a[NR/2+1])/2); printf "%d %.1f %d %d %d", m, s/NR, a[1], a[NR], s}')
EOF
echo "[post] width: median=${MEDW} mean=${MEANW} range=${MINW}-${MAXW}"
WIDTH_NOTE=""
if [ "${MEDW:-0}" -gt 100 ] 2>/dev/null; then
  WIDTH_NOTE="median width ${MEDW}bp is nucleosome-scale, not TF-scale (~10-30bp)"
  echo "[post] NOTE: $WIDTH_NOTE" >&2
fi

# --- 2. fraction in peaks --------------------------------------------------
IN_PEAKS=""; FRAC_PEAKS=""
if [ -n "$PEAKS" ] && [ -s "$PEAKS" ]; then
  IN_PEAKS=$(bedtools intersect -u -a "$FP" -b "$PEAKS" 2>/dev/null | wc -l | tr -d ' ')
  FRAC_PEAKS=$(awk -v a="$IN_PEAKS" -v b="$N" 'BEGIN{printf "%.4f", (b?a/b:0)}')
  echo "[post] ${IN_PEAKS}/${N} footprints inside peaks (${FRAC_PEAKS})"
fi

# --- 1a. deaminase: centre vs flank C→T edit rate (not cut density) --------
DEAM_JSON=""; DEAM_CTR=""; DEAM_CTRL=""; DEAM_VS=""
if [ "$ASSAY_NORM" = "DEAMINASE" ] && [ -n "$BAM" ] && [ -s "$BAM" ]; then
  DEAM_JSON="$AN/deamination_edit_qc.json"
  SIZES="$AN/chrom.sizes"
  if [ ! -s "$SIZES" ]; then
    samtools view -H "$BAM" 2>/dev/null | awk '/^@SQ/{sn="";ln=""; for(i=2;i<=NF;i++){
      if($i ~ /^SN:/) sn=substr($i,4); if($i ~ /^LN:/) ln=substr($i,4)}
      if(sn!="" && ln!="") print sn"\t"ln}' > "$SIZES" || true
  fi
  DEAM_ARGS=(--bam "$BAM" --footprints "$FP" --out-json "$DEAM_JSON" --max-sites "$MAX_SITES")
  [ -n "$PEAKS" ] && [ -s "$PEAKS" ] && DEAM_ARGS+=(--peaks "$PEAKS")
  [ -s "$SIZES" ] && DEAM_ARGS+=(--chrom-sizes "$SIZES")
  if python3 "$HERE/../deaminase/deamination_edit_qc.py" "${DEAM_ARGS[@]}" 2>&1; then
    DEAM_CTR=$(python3 -c "import json; d=json.load(open('$DEAM_JSON')); print(d.get('centre_flank_ct_edit_ratio') or '')" 2>/dev/null || true)
    DEAM_CTRL=$(python3 -c "import json; d=json.load(open('$DEAM_JSON')); print(d.get('control_centre_flank_ct_edit_ratio') or '')" 2>/dev/null || true)
    DEAM_VS=$(python3 -c "import json; d=json.load(open('$DEAM_JSON')); print(d.get('ct_edit_ratio_vs_control') or '')" 2>/dev/null || true)
  else
    echo "[post] deaminase edit-rate QC failed — see stderr above" >&2
  fi
fi

# --- 1b. aggregate cut-site profile (DNase/ATAC — not deaminase) ----------
PROFILE_PNG=""; MATRIX=""; DIP=""; CTRL_DIP=""
if [ "$ASSAY_NORM" != "DEAMINASE" ] && [ -n "$BAM" ] && [ -s "$BAM" ] && command -v computeMatrix >/dev/null 2>&1; then
  [ -f "${BAM}.bai" ] || samtools index "$BAM" 2>/dev/null || true
  CENTRES="$AN/centres.bed"
  # Cap with awk, never `head`: `head` exits as soon as it has N lines and closes
  # the pipe, so the upstream `sort` dies of SIGPIPE (status 141). Under
  # `set -euo pipefail` that aborts the whole driver the moment a run yields more
  # footprints than --max-sites — i.e. on every real run. The failure leaves a
  # truncated centres.bed, no stats.json, and an EMPTY stderr, so it reads as a
  # silent death rather than a pipeline error. awk drains the stream to EOF, so
  # no writer is ever signalled.
  awk 'BEGIN{OFS="\t"}{m=int(($2+$3)/2); if(m>0) print $1,m,m+1,($4==""?".":$4),($5==""?"0":$5),"."}' "$FP" \
    | sort -k1,1 -k2,2n | awk -v n="$MAX_SITES" 'NR<=n' > "$CENTRES"

  # Subset the BAM to the windows FIRST. bamCoverage at binSize 1 walks every
  # contig in the header — 455 of them for hg38 — and on a full library that does
  # not finish in any reasonable time. The profile only ever looks at footprint
  # centres +/- flank, so everything else is wasted work.
  WIN="$AN/windows.bed"
  awk -v f="$FLANK" 'BEGIN{OFS="\t"}{s=$2-f; if(s<0)s=0; print $1,s,$3+f}' "$CENTRES" \
    | sort -k1,1 -k2,2n | bedtools merge -i - > "$WIN"
  SUB="$AN/windows.bam"
  echo "[post] subsetting the BAM to $(wc -l < "$WIN" | tr -d ' ') profile window(s)"
  samtools view -b -L "$WIN" -o "$SUB" "$BAM" 2>/dev/null && samtools index "$SUB" 2>/dev/null \
    && BAM="$SUB"

  # Cut-site track via bedtools genomecov -5, NOT deeptools bamCoverage.
  # bamCoverage --binSize 1 writes a bin for every base of the genome — about
  # 3.1e9 of them for hg38 — regardless of how few reads there are; on 81k reads
  # in 24 windows it had not finished after eight minutes. genomecov emits only
  # the intervals that carry signal, so it is sparse and effectively instant.
  # `-5` takes the 5'-most base of each alignment, strand-aware, which on the
  # assay-corrected BAM is exactly the insertion site.
  BW="$AN/cutsites.bw"
  BG="$AN/cutsites.bedGraph"
  SIZES="$AN/chrom.sizes"
  samtools view -H "$BAM" | awk '/^@SQ/{sn="";ln=""; for(i=2;i<=NF;i++){
      if($i ~ /^SN:/) sn=substr($i,4); if($i ~ /^LN:/) ln=substr($i,4)}
      if(sn!="" && ln!="") print sn"\t"ln}' > "$SIZES"
  echo "[post] building a sparse 1bp cut-site track (bedtools genomecov -5)"
  if bedtools genomecov -5 -bg -ibam "$BAM" 2>/dev/null | sort -k1,1 -k2,2n > "$BG" \
     && [ -s "$BG" ] && bedGraphToBigWig "$BG" "$SIZES" "$BW" 2>/dev/null; then
    MATRIX="$AN/profile_matrix.gz"
    if computeMatrix reference-point -S "$BW" -R "$CENTRES" \
         --referencePoint center -a "$FLANK" -b "$FLANK" --binSize 1 \
         -p "$THREADS" -o "$MATRIX" >/dev/null 2>&1; then
      PROFILE_PNG="$AN/footprint_profile.png"
      plotProfile -m "$MATRIX" -o "$PROFILE_PNG" \
        --plotTitle "Cut-site density around called footprints" \
        --regionsLabel "footprints" --samplesLabel "cut sites" >/dev/null 2>&1 \
        || PROFILE_PNG=""
      plotHeatmap -m "$MATRIX" -o "$AN/footprint_heatmap.png" >/dev/null 2>&1 || true
      # Quantify the dip rather than leaving it to the eye: centre mean vs flank mean.
      # Written to a file so the control below runs the IDENTICAL computation —
      # a control measured a different way is not a control.
      cat > "$AN/_ratio.py" <<'PY'
import gzip, sys
import numpy as np
rows = []
with gzip.open(sys.argv[1], "rt") as fh:
    for line in fh:
        if line.startswith("@"):
            continue
        f = line.rstrip("\n").split("\t")[6:]
        rows.append([float(x) if x not in ("", "nan", "NA") else np.nan for x in f])
if rows:
    m = np.nanmean(np.array(rows, dtype=float), axis=0)
    n = len(m); c = n // 2
    try:
        width = max(6, int(sys.argv[2]))
    except (ValueError, IndexError):
        width = 20

    # The flank must be LOCAL. Comparing the footprint centre against the far
    # edge of a +/-200bp window measures the accessibility peak's own shape, not
    # protection: cut density falls away from a peak summit regardless of whether
    # anything is bound, so that comparison reports ~1.7x on 11bp Wellington calls
    # that sit near peak centres. Taking the flank from the bases immediately
    # outside the footprint holds the broad shape roughly constant and leaves the
    # local depletion.
    half = max(3, width // 2)
    inner, outer = half, min(c - 1, int(half + max(15, 2 * width)))
    centre = np.nanmean(m[c - half:c + half + 1])
    flank = np.nanmean(np.concatenate([m[c - outer:c - inner], m[c + inner:c + outer]]))
    with open(sys.argv[3], "w") as out:
        out.write("offset\tmean_cuts\n")
        for i, v in enumerate(m):
            out.write(f"{i - c}\t{v:.6g}\n")
    if flank and flank == flank and flank > 0:
        print(round(float(centre / flank), 4))
PY
      DIP=$(python3 "$AN/_ratio.py" "$MATRIX" "$MEDW" "$AN/profile.tsv" 2>/dev/null || echo "")
      if [ -n "$DIP" ]; then
        echo "[post] centre/flank cut ratio = $DIP"
      fi

      # MATCHED CONTROL. The centre/flank ratio cannot be read on its own. Tested
      # here: 38 Wellington calls gave 0.65, and 38 RANDOM intervals of the same
      # width shuffled within the same peaks gave 0.78 — so an absolute threshold
      # of "below 0.9 means protection" would have called the random set real.
      # Some depletion at any interval centre comes from sparse coverage and peak
      # shape, and the only honest reference is a width- and region-matched
      # control run through the identical pipeline.
      if [ -n "$PEAKS" ] && [ -s "$PEAKS" ] && command -v bedtools >/dev/null 2>&1; then
        CTRL="$AN/control_centres.bed"
        if bedtools shuffle -i "$FP" -g "$SIZES" -incl "$PEAKS" -seed 1 -noOverlapping 2>/dev/null \
             | awk 'BEGIN{OFS="\t"}{m=int(($2+$3)/2); if(m>0) print $1,m,m+1,".","0","."}' \
             | sort -k1,1 -k2,2n | awk -v n="$MAX_SITES" 'NR<=n' > "$CTRL" && [ -s "$CTRL" ]; then
          CMAT="$AN/control_matrix.gz"
          if computeMatrix reference-point -S "$BW" -R "$CTRL" --referencePoint center \
               -a "$FLANK" -b "$FLANK" --binSize 1 -p "$THREADS" -o "$CMAT" >/dev/null 2>&1; then
            CTRL_DIP=$(python3 "$AN/_ratio.py" "$CMAT" "$MEDW" "$AN/control_profile.tsv" 2>/dev/null || echo "")
            [ -n "$CTRL_DIP" ] && echo "[post] matched random control ratio = $CTRL_DIP"
          fi
        fi
      fi
    fi
  else
    echo "[post] could not build the cut-site track — skipping the profile" >&2
  fi
fi

# --- 4. motif content ------------------------------------------------------
MOTIF_HITS=""
if [ -n "$MOTIF_DB" ] && [ -s "$MOTIF_DB" ] && [ -n "$FASTA" ] && [ -s "$FASTA" ] \
   && command -v fimo >/dev/null 2>&1; then
  echo "[post] scanning footprint sequence for motifs (FIMO)"
  SEQ="$AN/footprints.fa"
  head -"$MAX_SITES" "$FP" | bedtools getfasta -fi "$FASTA" -bed - -fo "$SEQ" 2>/dev/null || SEQ=""
  if [ -n "$SEQ" ] && [ -s "$SEQ" ]; then
    if fimo --verbosity 1 --thresh 1e-4 --oc "$AN/fimo" "$MOTIF_DB" "$SEQ" >/dev/null 2>&1; then
      MOTIF_HITS=$(grep -vc '^#\|^motif_id\|^$' "$AN/fimo/fimo.tsv" 2>/dev/null || echo 0)
      echo "[post] $MOTIF_HITS motif hit(s) at p<1e-4"
    fi
  fi
fi

# --- 5. browser-ready copy -------------------------------------------------
TABIX=""
if command -v bgzip >/dev/null 2>&1 && command -v tabix >/dev/null 2>&1; then
  sort -k1,1 -k2,2n "$FP" | bgzip -c > "$AN/footprints.sorted.bed.gz"
  if tabix -p bed -f "$AN/footprints.sorted.bed.gz" 2>/dev/null; then
    TABIX="$AN/footprints.sorted.bed.gz"
    echo "[post] tabix-indexed -> $TABIX"
  fi
fi

IS_DEAM=False; HAS_DEAM_JSON=False; HAS_WIDTH_NOTE=False
[ "$ASSAY_NORM" = "DEAMINASE" ] && IS_DEAM=True
[ -n "$DEAM_JSON" ] && [ -s "$DEAM_JSON" ] && HAS_DEAM_JSON=True
[ -n "$WIDTH_NOTE" ] && HAS_WIDTH_NOTE=True

python3 - "$STATS" <<PY
import json, sys
# Booleans are computed in shell and injected as literals. Interpolating the assay
# name straight into a Python comparison produced a shell-style "=" inside Python,
# (a shell-style operator inside Python), which killed the whole stats step with a
# SyntaxError — so no deaminase run could ever finish its QC.
IS_DEAM = $IS_DEAM
HAS_DEAM_JSON = $HAS_DEAM_JSON
HAS_WIDTH_NOTE = $HAS_WIDTH_NOTE
def num(x, cast=float):
    try: return cast(x)
    except (TypeError, ValueError): return None
d = {
  "n_footprints": num("$N", int),
  "assay": "$ASSAY" or None,
  "width": {"median": num("$MEDW", int), "mean": num("$MEANW"),
            "min": num("$MINW", int), "max": num("$MAXW", int),
            "total_bp": num("$TOTBP", int)},
  "in_peaks": num("$IN_PEAKS", int),
  "fraction_in_peaks": num("$FRAC_PEAKS"),
  "centre_flank_cut_ratio": num("$DIP"),
  "control_centre_flank_cut_ratio": num("$CTRL_DIP"),
  "centre_flank_ct_edit_ratio": num("$DEAM_CTR"),
  "control_centre_flank_ct_edit_ratio": num("$DEAM_CTRL"),
  "ct_edit_ratio_vs_control": num("$DEAM_VS"),
  "deamination_qc_json": "$DEAM_JSON" or None,
  "profile_png": "$PROFILE_PNG" or None,
  "motif_hits": num("$MOTIF_HITS", int),
  "tabix": "$TABIX" or None,
}
if HAS_DEAM_JSON and __import__("os").path.isfile("$DEAM_JSON"):
    import json as _json
    _dq = _json.load(open("$DEAM_JSON"))
    d["assay_qc"] = _dq.get("assay_qc")
    notes = list(_dq.get("notes") or [])
else:
    notes = []
if HAS_WIDTH_NOTE: notes.append("$WIDTH_NOTE")
r, c = d["centre_flank_cut_ratio"], d["control_centre_flank_cut_ratio"]
if not IS_DEAM and r is not None and c:
    # Judge against the matched control, never against an absolute number. On the
    # test data the calls sat at 0.65 and random width-matched intervals in the
    # same peaks at 0.78, so "below 0.9" alone would have passed the random set.
    d["depletion_vs_control"] = round(r / c, 4)
    if r < c * 0.85:
        notes.append(f"cut density at footprint centres is {r:.2f} of flank versus "
                     f"{c:.2f} for width-matched random intervals in the same peaks "
                     f"— depleted beyond the control, consistent with protection")
    elif r > c * 1.15:
        notes.append(f"footprint centres are LESS depleted ({r:.2f}) than matched "
                     f"random intervals ({c:.2f}). The calls are anti-correlated "
                     f"with protection; suspect an uncorrected cut-site convention.")
    else:
        notes.append(f"footprint centres ({r:.2f}) are no more depleted than "
                     f"width-matched random intervals in the same peaks ({c:.2f}) — "
                     f"the cut data does not support these calls as footprints")
elif not IS_DEAM and r is not None:
    notes.append(f"centre/flank cut ratio {r:.2f}, but no matched control was "
                 f"computed (needs --peaks), so this number cannot be interpreted "
                 f"on its own — some depletion appears at any interval centre")
if IS_DEAM:
    # Deaminase QC is the C->T edit rate at centres versus flanks, compared with
    # width-matched random intervals in the same peaks. Cut-site depletion is not
    # interpretable here: these fragment ends are not enzymatic cuts.
    calls = d["centre_flank_ct_edit_ratio"]
    ctrl = d["control_centre_flank_ct_edit_ratio"]
    vs = d["ct_edit_ratio_vs_control"]
    if vs is not None and ctrl:
        if vs < 0.9:
            notes.append(f"deaminase: centre/flank C->T edit ratio {calls:.2f} "
                         f"vs {ctrl:.2f} for width-matched random intervals in the "
                         f"same peaks (ratio {vs:.2f}) - centres are deaminated less "
                         f"than flanks beyond the control, consistent with protection "
                         f"at TF-bound positions")
        elif vs > 1.1:
            notes.append(f"deaminase: centre/flank C->T edit ratio {calls:.2f} vs "
                         f"{ctrl:.2f} for the matched control (ratio {vs:.2f}) - "
                         f"centres are LESS protected than random intervals; the "
                         f"edit data does not support these calls as footprints")
        else:
            notes.append(f"deaminase: centre/flank C->T edit ratio {calls:.2f} "
                         f"tracks the matched control ({ctrl:.2f}, ratio {vs:.2f}) - "
                         f"the edit data neither supports nor refutes the calls")
    else:
        notes.append("deaminase: no C->T edit-rate QC was produced (the BAM must "
                     "carry MD tags); cut-site density is not interpretable for "
                     "this assay, so this run has no assay-matched specificity check")
d["notes"] = notes
json.dump(d, open(sys.argv[1], "w"), indent=2)
for n in notes: print(f"[post] {n}")
PY
echo "[post] -> $STATS"
