#!/usr/bin/env bash
# TOBIAS driver — faithful port of the validated HPC pipeline, restructured to run
# INSIDE tobias.sif as one entrypoint.
#
# Ports pipelines/tobias/pipeline.py: generate YAML config -> run the in-image
# TOBIAS_snakemake workflow targeting the BINDetect bound BED -> footprints.bed
# (tobias_bed.py: reformat bound BED, col5 = footprint score).
#
# The TOBIAS_snakemake workflow + snakemake live in the image (conda env `bio`).
# json_to_yaml.py and wilson.snake are shipped in this directory; the registry
# bind-mounts wilson.snake over the image's copy (offline-safe, no github fetch).
#
# Registry command:
#   bash {drivers}/tobias/run_tobias.sh --bam {bam} --peaks {peaks} --motifs {motif_db} \
#        --genome-fasta {genome_fasta} --outdir {outdir} --sample {sample} --threads {threads}
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
# python, samtools, and snakemake are in conda env bio, not on the image PATH.
if [ -d /opt/conda/envs/bio/bin ]; then
  export PATH="/opt/conda/envs/bio/bin:$PATH"
fi
source "$HERE/../_lib/py.sh"
source "$HERE/../_lib/assay.sh"
MCP_PY="$(_mcp_py)" || exit 3
source "$HERE/../_lib/resolve_inputs.sh"

BAM=""; PEAKS=""; MOTIFS=""; FASTA=""; OUTDIR=""; SAMPLE="sample"; THREADS=16
GTF=""; BLACKLIST=""; ASSAY=""; PRE_SHIFTED=""; MAX_MOTIFS=0; TF_LIST=""
MACS="--nomodel --shift -100 --extsize 200 --broad"; ATACORRECT=""; FOOTPRINTING=""; BINDETECT="--skip-excel"
while [ $# -gt 0 ]; do
  case "$1" in
    --bam) BAM="$2"; shift 2;;
    --peaks) PEAKS="$2"; shift 2;;
    --motifs) MOTIFS="$2"; shift 2;;
    --genome-fasta) FASTA="$2"; shift 2;;
    --outdir) OUTDIR="$2"; shift 2;;
    --sample) SAMPLE="$2"; shift 2;;
    --threads) THREADS="$2"; shift 2;;
    --gtf) GTF="$2"; shift 2;;
    --blacklist) BLACKLIST="$2"; shift 2;;
    --assay) ASSAY="$2"; shift 2;;
    --pre-shifted) PRE_SHIFTED="$2"; shift 2;;
    --max-motifs) MAX_MOTIFS="$2"; shift 2;;
    --tf-list) TF_LIST="$2"; shift 2;;
    --macs) MACS="$2"; shift 2;;
    --atacorrect) ATACORRECT="$2"; shift 2;;
    --footprinting) FOOTPRINTING="$2"; shift 2;;
    --bindetect) BINDETECT="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done
resolve_inputs   # pick up anything _lib/run_prepare_inputs.sh converted
for req in BAM PEAKS MOTIFS FASTA OUTDIR; do
  [ -n "${!req}" ] || { echo "missing --$(echo "$req" | tr '[:upper:]' '[:lower:]')" >&2; exit 2; }
done
mkdir -p "$OUTDIR"
source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
case "$MAX_MOTIFS" in ""|"{"*) MAX_MOTIFS=0;; esac
if [ "$MAX_MOTIFS" -eq 0 ] 2>/dev/null && [ -f "$OUTDIR/tf_scope.json" ]; then
  MAX_FROM_SCOPE=$("$MCP_PY" -c "import json; d=json.load(open('$OUTDIR/tf_scope.json')); print(int(d.get('max_motifs') or 0))" 2>/dev/null || echo 0)
  case "$MAX_FROM_SCOPE" in ""|*[!0-9]*) MAX_FROM_SCOPE=0;; esac
  if [ "$MAX_FROM_SCOPE" -gt 0 ]; then
    MAX_MOTIFS="$MAX_FROM_SCOPE"
    echo "[tobias] max_motifs=$MAX_MOTIFS from tf_scope.json"
  fi
fi

# Materialize a real fasta file inside the run dir before writing the TOBIAS
# config. Nested snakemake (join_bound) re-validates run_info.fasta; a workspace
# symlink that later changes or becomes unavailable then fails after BINDetect
# already succeeded (State2 Job 42584: SpawnedJobError / missing hg38.fa).
FASTA_STABLE="$OUTDIR/input_genome.fa"
if [ -L "$FASTA" ] || [ "$FASTA" != "$FASTA_STABLE" ]; then
  mkdir -p "$(dirname "$FASTA_STABLE")"
  if command -v realpath >/dev/null 2>&1; then
    SRC_FA=$(realpath "$FASTA")
  else
    SRC_FA=$(readlink -f "$FASTA" 2>/dev/null || echo "$FASTA")
  fi
  if [ ! -s "$FASTA_STABLE" ] || ! cmp -s "$SRC_FA" "$FASTA_STABLE" 2>/dev/null; then
    cp -f "$SRC_FA" "$FASTA_STABLE"
  fi
  if [ -f "${SRC_FA}.fai" ] && [ ! -f "${FASTA_STABLE}.fai" ]; then
    cp -f "${SRC_FA}.fai" "${FASTA_STABLE}.fai" 2>/dev/null || true
  fi
  echo "[tobias] using stable genome fasta copy: $FASTA_STABLE (from $FASTA)"
  FASTA="$FASTA_STABLE"
fi
[ -s "$FASTA" ] || { echo "[tobias] genome fasta missing or empty: $FASTA" >&2; exit 3; }

# Cap MEME motifs when max_motifs>0 (smoke scope). Must happen before config.
# When a TF list is present, keep those names. The first N MEME records are not
# the confirmed TF scope: the demo MEME starts CTCF, SPIB, CEBPB, while the
# confirmed list is CTCF, CEBPB, BCL11A.
if [ "$MAX_MOTIFS" -gt 0 ] 2>/dev/null || { [ -n "$TF_LIST" ] && [ -f "$TF_LIST" ]; }; then
  MOTIFS_CAP="$OUTDIR/motifs_max${MAX_MOTIFS}.meme"
  "$MCP_PY" - "$MOTIFS" "$MOTIFS_CAP" "$MAX_MOTIFS" "$TF_LIST" <<'PY'
import sys
from pathlib import Path
src, dst, n = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3] or 0)
tf_path = Path(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4] else None
wanted = []
if tf_path is not None and tf_path.is_file():
    wanted = [line.strip() for line in tf_path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip() and not line.startswith("#")]
text = src.read_text(encoding="utf-8", errors="replace")
header, blocks, current = [], [], None
for line in text.splitlines(keepends=True):
    if line.startswith("MOTIF "):
        if current is not None:
            blocks.append(current)
        current = [line]
        continue
    if current is None:
        header.append(line)
    else:
        current.append(line)
if current is not None:
    blocks.append(current)
total = len(blocks)
def motif_name(block):
    parts = block[0].split()
    return parts[2] if len(parts) >= 3 else (parts[1] if len(parts) >= 2 else "")
if wanted:
    by_name = {}
    for block in blocks:
        by_name.setdefault(motif_name(block).upper(), block)
    chosen = [by_name[name.upper()] for name in wanted if name.upper() in by_name]
else:
    chosen = list(blocks)
if n > 0:
    chosen = chosen[:n]
out = list(header)
for block in chosen:
    out.extend(block)
dst.write_text("".join(out), encoding="utf-8")
kept = len(chosen)
print(f"[tobias] max_motifs={n}: kept {kept}/{total} MOTIF entries -> {dst}", flush=True)
if wanted:
    print("[tobias] tf_list kept " + ",".join(motif_name(block) for block in chosen), flush=True)
if kept < 1:
    raise SystemExit("max_motifs filter kept zero motifs")
PY
  MOTIFS="$MOTIFS_CAP"
fi

# ATACorrect 0.17.3 always applies +4/−5 and has no --read-shift. Cell Ranger
# (+4/−5 already applied) and deaminase edit sites are reverse-shifted first so
# that built-in shift lands on the original cut. Do not pass --read_shift.
assay_report tobias "$ASSAY" "ATAC-seq"
bash "$HERE/../hint/unshift_cellranger_bam.sh" --profile tobias --bam "$BAM" \
  --outdir "$OUTDIR" --assay "$ASSAY" --pre-shifted "$PRE_SHIFTED" --threads "$THREADS" || exit $?
if [ -s "$OUTDIR/hint_bam.plan" ]; then
  BAM=$(sed -n '1p' "$OUTDIR/hint_bam.plan")
fi
if printf '%s' " $ATACORRECT " | grep -Eq -- '--read[-_]shift'; then
  echo "[tobias] dropping --read_shift/--read-shift (ATACorrect 0.17.3 has no such flag)" >&2
  _kept=""
  _skip=0
  for _tok in $ATACORRECT; do
    if [ "$_skip" -gt 0 ]; then
      case "$_tok" in
        --*) _skip=0 ;;
        *) _skip=$((_skip - 1)); continue ;;
      esac
    fi
    case "$_tok" in
      --read_shift|--read-shift) _skip=2; continue ;;
    esac
    _kept="${_kept:+$_kept }$_tok"
  done
  ATACORRECT="$_kept"
fi

# --- resolve snakemake binary (mirrors pipeline preflight probes) ---
BIO_PY="/opt/conda/envs/bio/bin/python"

# The TOBIAS_snakemake rules shell out to samtools/bedtools by bare name
# (preprocessing.snake's conditionbam does `samtools sort ...`), but those live
# only in the image's conda `bio` env, not on the default PATH. Snakemake runs
# each rule in a plain shell, so without this the workflow dies at the very first
# rule with a bare "Error in rule conditionbam: message: None".
if [ -d /opt/conda/envs/bio/bin ]; then
  export PATH="/opt/conda/envs/bio/bin:$PATH"
  echo "[tobias] PATH += /opt/conda/envs/bio/bin (snakemake rules call samtools by name)"
fi
if command -v snakemake >/dev/null 2>&1; then SM=(snakemake)
elif [ -x /opt/conda/envs/bio/bin/snakemake ]; then SM=(/opt/conda/envs/bio/bin/snakemake)
elif [ -x /opt/conda/bin/snakemake ]; then SM=(/opt/conda/bin/snakemake)
elif "$MCP_PY" -m snakemake --version >/dev/null 2>&1; then SM=("$MCP_PY" -m snakemake)
elif [ -x "$BIO_PY" ]; then SM=("$BIO_PY" -m snakemake)
else echo "snakemake not found in TOBIAS image" >&2; exit 3; fi

# python with PyYAML for json_to_yaml (base python3 may lack yaml)
if [ -x "$BIO_PY" ] && "$BIO_PY" -c 'import yaml' 2>/dev/null; then YAML_PY="$BIO_PY"
elif "$MCP_PY" -c 'import yaml' 2>/dev/null; then YAML_PY="$MCP_PY"
else echo "PyYAML not available in TOBIAS image" >&2; exit 3; fi

# --- write JSON config, then convert to YAML (json_to_yaml.py, verbatim from pipeline) ---
JSON="$OUTDIR/.tobias_config_input.json"
YAML="$OUTDIR/tobias_config.yaml"
"$BIO_PY" - "$SAMPLE" "$BAM" "$FASTA" "$MOTIFS" "$PEAKS" "$OUTDIR" "$GTF" "$BLACKLIST" \
         "$MACS" "$ATACORRECT" "$FOOTPRINTING" "$BINDETECT" > "$JSON" <<'PY'
import json, sys
(sample, bam, fasta, motifs, peaks, outdir, gtf, blacklist,
 macs, atac, fp, bd) = sys.argv[1:13]
cfg = {
    "data": {sample: [bam]},
    "run_info": {
        "organism": "human", "fasta": fasta,
        "blacklist": blacklist or "", "gtf": gtf or "",
        "motifs": motifs, "output": outdir, "peaks": peaks, "wilson_zip": "",
    },
    "flags": {"plot_comparison": False, "plot_correction": False,
              "plot_venn": False, "coverage": False, "wilson": False},
    "macs": macs, "atacorrect": atac, "footprinting": fp, "bindetect": bd,
}
print(json.dumps(cfg))
PY
"$YAML_PY" - <<'PY' "$JSON" "$YAML"
import json, os, sys, tempfile
from pathlib import Path
import yaml

json_path, yaml_path = sys.argv[1], sys.argv[2]
data = json.loads(Path(json_path).read_text())
# Snakemake rejects empty-string values for path-like config keys (it tries to
# abspath("") which fails). The TOBIAS Snakefile ALSO requires these keys to be
# present in run_info. Substitute a non-empty placeholder file when the caller
# didn't supply one — use a tiny empty placeholder so preprocessing.snake's
# copy_flatfiles rule has a real (and distinct per-key) source path. The TOBIAS
# Snakefile also rejects duplicate output patterns, so each empty key needs its
# own placeholder file.
ri = data.get("run_info", {})
for k in ("blacklist", "gtf", "wilson_zip"):
    if ri.get(k, "") == "":
        ph = Path(tempfile.gettempdir()) / f"tobias_{k}.bed"
        if not ph.exists():
            ph.write_text("")
        ri[k] = str(ph)
Path(yaml_path).write_text(yaml.safe_dump(data, sort_keys=False))
PY

# --- run snakemake targeting only the bound BED (skips plots) ---
BOUND="$OUTDIR/overview/all_${SAMPLE}_bound.bed"
echo "[tobias] snakemake -> $BOUND"
( cd "$OUTDIR" && "${SM[@]}" -s /app/TOBIAS_snakemake/Snakefile \
    --configfile "$YAML" --cores "$THREADS" --rerun-incomplete "$BOUND" )

# --- footprints.bed: keep motif label (col4) for native import; score = last numeric col ---
OUT_BED="$OUTDIR/footprints.bed"
if [ -s "$BOUND" ]; then
  awk -F'\t' '
    { s=$0; if (s ~ /^#/ || s ~ /^track/ || s ~ /^browser/) next
      if (NF < 4) next
      if ($3+0 <= $2+0) next
      score=0; for (i=NF;i>=1;i--) { if ($i+0==$i && $i!="") { score=$i; break } }
      motif=$4; if (motif=="") motif="."
      printf "%s\t%d\t%d\t%s\t%.6g\t.\n", $1,$2,$3,motif,score }
  ' "$BOUND" > "$OUT_BED"
else
  echo "[tobias] WARNING: no bound BED produced — writing empty footprints.bed" >&2
  : > "$OUT_BED"
fi
echo "[tobias] done: $(wc -l < "$OUT_BED" | tr -d ' ') footprints -> $OUT_BED"
