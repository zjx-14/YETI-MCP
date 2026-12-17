#!/usr/bin/env bash
# Pick the largest file matching a glob, safely.
#
# Replaces `find ... | xargs -r ls -S | head -1`, which has two failure modes that
# bit Wellington in a real run:
#   * paths with spaces are word-split by xargs, so `ls` fails on the fragments —
#     and pyDNase ALWAYS writes a directory literally named "p value cutoffs";
#   * under `set -o pipefail` that non-zero xargs kills the whole script, so the
#     caller's "no output -> write an empty BED" branch never runs and the driver
#     dies at 123 instead of reporting cleanly.
# Null-delimited, no xargs, and it never returns non-zero.

pick_largest() {                 # $1 = search dir, $2 = -name glob
  local dir="$1" glob="$2" best="" best_sz=0 f sz
  [ -d "$dir" ] || { printf ''; return 0; }
  while IFS= read -r -d "" f; do
    sz=$(stat -c %s "$f" 2>/dev/null || stat -f %z "$f" 2>/dev/null || echo 0)
    [ "$sz" -gt "$best_sz" ] 2>/dev/null && { best_sz="$sz"; best="$f"; }
  done < <(find "$dir" -name "$glob" -size +0c -print0 2>/dev/null)
  printf '%s' "$best"
  return 0
}
