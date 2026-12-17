#!/usr/bin/env bash
# Build PeakSeq mappability mapdir (chrNb.out) for DNase2TF.
#
# Port of pipelines/dnase2tf/pipeline.py step4_peakseq. Runs inside dnase2tf.sif
# (PeakSeq binaries under /opt/PeakSeq). Reuses cache when
#   <mapdir>/peakseq_mappability_readlen_<N>.ok
# already exists.
#
# Registry / MCP:
#   bash {drivers}/dnase2tf/run_peakseq_build.sh --assemseqdir {assemseqdir} \
#        --mapdir {mapdir} --readlen {readlen} --jobs {threads} --keep-work {keep_work}
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
source "$HERE/../_lib/py.sh"
MCP_PY="$(_mcp_py)" || exit 3

ASSEMSEQDIR=""; MAPDIR=""; READLEN=""; JOBS=4; KEEP_WORK=0; CHR_RE='^chr([1-9]|1[0-9]|2[0-2]|[XYM])\.fa$'
while [ $# -gt 0 ]; do
  case "$1" in
    --assemseqdir) ASSEMSEQDIR="$2"; shift 2;;
    --mapdir) MAPDIR="$2"; shift 2;;
    --readlen) READLEN="$2"; shift 2;;
    --jobs) JOBS="$2"; shift 2;;
    --keep-work) KEEP_WORK="$2"; shift 2;;
    --chr-re) CHR_RE="$2"; shift 2;;
    *) echo "unknown arg: $1" >&2; exit 2;;
  esac
done

case "$ASSEMSEQDIR" in ""|"{"*) echo "[peakseq] --assemseqdir is required" >&2; exit 2;; esac
case "$MAPDIR" in ""|"{"*) echo "[peakseq] --mapdir is required" >&2; exit 2;; esac
case "$READLEN" in ""|"{"*) echo "[peakseq] --readlen is required (sequencing read length / PeakSeq merlen)" >&2; exit 2;; esac
case "$JOBS" in ""|"{"*) JOBS=4;; esac
case "$KEEP_WORK" in 1|true|TRUE|yes|YES|on|ON) KEEP_WORK=1;; *) KEEP_WORK=0;; esac

[ -d "$ASSEMSEQDIR" ] || { echo "[peakseq] assemseqdir not found: $ASSEMSEQDIR" >&2; exit 3; }
mkdir -p "$MAPDIR"

OK="$MAPDIR/peakseq_mappability_readlen_${READLEN}.ok"
if [ -f "$OK" ]; then
  n=$(ls -1 "$MAPDIR"/*b.out 2>/dev/null | wc -l | tr -d ' ')
  echo "[peakseq] cache hit: $OK ($n *b.out files) — skipping build"
  exit 0
fi

# Serialize concurrent builds for the same merlen (matches pipeline flock).
LOCK="$MAPDIR/.peakseq_mer${READLEN}.build.lock"
exec 9>"$LOCK"
if command -v flock >/dev/null 2>&1; then
  flock 9
fi
if [ -f "$OK" ]; then
  echo "[peakseq] cache hit after lock: $OK — skipping build"
  exit 0
fi

WORK="$MAPDIR/peakseq_mer${READLEN}_build"
rm -rf "$WORK"
mkdir -p "$WORK"

# Symlink MAIN_CHR FASTAs into the work dir (PeakSeq compile expects cwd *.fa).
linked=0
shopt -s nullglob
for fa in "$ASSEMSEQDIR"/*.fa; do
  base=$(basename "$fa")
  if [[ "$base" =~ $CHR_RE ]]; then
    ln -sfn "$fa" "$WORK/$base"
    linked=$((linked + 1))
  fi
done
shopt -u nullglob
[ "$linked" -gt 0 ] || { echo "[peakseq] no *.fa matched chr RE in $ASSEMSEQDIR" >&2; exit 4; }
echo "[peakseq] linked $linked chromosome FASTAs; merlen=$READLEN jobs=$JOBS"

cp -f "$HERE/peakseq_compile.py" "$WORK/_peakseq_compile.py"
(
  cd "$WORK"
  export PATH="/opt/PeakSeq:${PATH:-}"
  "$MCP_PY" _peakseq_compile.py "$READLEN" "$JOBS"
)
rm -f "$WORK/_peakseq_compile.py"

moved=0
shopt -s nullglob
for b in "$WORK"/*b.out; do
  mv -f "$b" "$MAPDIR/$(basename "$b")"
  moved=$((moved + 1))
done
shopt -u nullglob
[ "$moved" -gt 0 ] || { echo "[peakseq] no *b.out produced under $WORK" >&2; exit 5; }

touch "$OK"
if [ "$KEEP_WORK" -eq 0 ]; then
  rm -rf "$WORK"
  echo "[peakseq] removed work dir"
else
  echo "[peakseq] kept work dir: $WORK"
fi
echo "[peakseq] done: $moved mappability files -> $MAPDIR (marker $OK)"
