#!/usr/bin/env bash
# Time the peer demos from independent environments, one after another.
#
# Each environment is its own checkout root under <repo>/independent/<id>/.
# It has its own data, images, reference, virtualenv, output, and logs.
# Caller code is linked from this repo so the runs use one agent source
# without sharing a writable demo tree. After a peer finishes, its images,
# unpacked data, and virtualenv are removed. Logs and output stay.
#
#   ./scripts/from_zero_each.sh
set -u

DEMO="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$(cd "$DEMO/../.." && pwd)"
BASE="$REPO/independent"
if [ -x "$HOME/.local/bin/apptainer" ]; then
  export PATH="$HOME/.local/bin:$PATH"
fi
unset YETI_DEMO_PEER YETI_DEMO_ALLOW_LOCAL_ARCHIVE

ONLY=""
if [ "${1:-}" = "--only" ]; then
  ONLY="$2"
  shift 2
fi

seconds_since() {
  echo $(( $(date +%s) - $1 ))
}

run_one() {
  local id="$1"
  shift
  local root="$DEMO"
  if [ -n "$ONLY" ]; then
    root="$(cd "$(dirname "$0")/.." && pwd)"
  fi
  cd "$root"
  mkdir -p logs
  local report="$root/logs/from_zero_each.tsv"
  printf 'demo\treset_s\tsetup_s\trun_s\ttotal_s\tstatus\tended\n' > "$report"
  local t0 t reset_s setup_s run_s total status
  echo "=== $id wipe $(date -Iseconds) root=$root ==="
  t0=$(date +%s)
  t=$(date +%s)
  if ! bash "$root/scripts/reset_demo_env.sh" --full; then
    total=$(seconds_since "$t0")
    printf '%s\t\t\t\t%s\treset_failed\t%s\n' "$id" "$total" "$(date -Iseconds)" >> "$report"
    echo "=== $id reset_failed total=${total}s ==="
    return 1
  fi
  reset_s=$(seconds_since "$t")
  t=$(date +%s)
  if ! bash "$root/setup_demo.sh"; then
    setup_s=$(seconds_since "$t")
    total=$(seconds_since "$t0")
    printf '%s\t%s\t%s\t\t%s\tsetup_failed\t%s\n' "$id" "$reset_s" "$setup_s" "$total" "$(date -Iseconds)" >> "$report"
    echo "=== $id setup_failed total=${total}s ==="
    return 1
  fi
  setup_s=$(seconds_since "$t")
  t=$(date +%s)
  status=OK
  if ! "$@"; then
    status=run_failed
  fi
  run_s=$(seconds_since "$t")
  total=$(seconds_since "$t0")
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$id" "$reset_s" "$setup_s" "$run_s" "$total" "$status" "$(date -Iseconds)" >> "$report"
  echo "=== $id $status total=${total}s reset=${reset_s}s setup=${setup_s}s run=${run_s}s ==="
  [ "$status" = OK ]
}

prepare_env() {
  local id="$1"
  local dest="$BASE/$id"
  rm -rf "$dest"
  mkdir -p "$dest/mcp-footprinting-agent/data" "$dest/scripts" "$dest/agent" "$dest/demo/minimal"
  git init -b test "$dest" >/dev/null
  ln -s "$REPO/mcp-footprinting-agent/mcp_footprint" "$dest/mcp-footprinting-agent/mcp_footprint"
  ln -s "$REPO/mcp-footprinting-agent/drivers" "$dest/mcp-footprinting-agent/drivers"
  ln -s "$REPO/mcp-footprinting-agent/registry" "$dest/mcp-footprinting-agent/registry"
  cp -a "$REPO/mcp-footprinting-agent/requirements.txt" "$dest/mcp-footprinting-agent/requirements.txt"
  cp -a "$REPO/mcp-footprinting-agent/requirements.lock" "$dest/mcp-footprinting-agent/requirements.lock"
  cp -a "$REPO/mcp-footprinting-agent/data/benchmark_results.json" "$dest/mcp-footprinting-agent/data/benchmark_results.json"
  cp -a "$REPO/mcp-footprinting-agent/data/benchmark_catalog.json" "$dest/mcp-footprinting-agent/data/benchmark_catalog.json"
  cp -a "$REPO/scripts/run_yeti_mcp.sh" "$REPO/scripts/mcp_tree_digest.py" "$REPO/scripts/sync_mcp_tree.sh" "$dest/scripts/"
  cp -a "$REPO/agent/yeti_mcp" "$dest/agent/yeti_mcp"
  cp -a "$DEMO/scripts" "$DEMO/config" "$DEMO/resources" "$dest/demo/minimal/"
  cp -a "$DEMO/setup_demo.sh" "$DEMO/run_demo.sh" "$DEMO/run_singlecell.sh" "$dest/demo/minimal/"
  cp -a "$0" "$dest/demo/minimal/scripts/from_zero_each.sh"
  chmod +x "$dest/demo/minimal/"*.sh "$dest/demo/minimal/scripts/"*.sh "$dest/scripts/"*.sh
}

if [ -n "$ONLY" ]; then
  run_one "$ONLY" "$@"
  exit $?
fi

mkdir -p "$BASE"
REPORT="$BASE/from_zero_sequential.tsv"
echo "=== independent environments, one at a time, under $BASE $(date -Iseconds) ==="
printf 'demo\tenv\treset_s\tsetup_s\trun_s\ttotal_s\tstatus\tended\n' > "$REPORT"

release_heavy() {
  local root="$1"
  rm -rf \
    "$root/data" "$root/reference" "$root/images" \
    "$root/resources/fimo_chr19" "$root/.venv" \
    "$root/logs/download-cache" \
    "${YETI_HOST_STATE_DIR:-$HOME/.cache/yeti-mcp}/demo/download-cache"
  mkdir -p "$root/data" "$root/reference" "$root/images" "$root/resources" "$root/logs"
  echo "released heavy files under $root; logs and output kept"
}

demo_command() {
  case "$1" in
    bulk_motif_agnostic) printf '%s\n' "./run_demo.sh motif-agnostic" ;;
    bulk_motif_informed) printf '%s\n' "./run_demo.sh motif-informed" ;;
    scatac_motif_agnostic) printf '%s\n' "./run_singlecell.sh scatac motif-agnostic" ;;
    scatac_motif_informed) printf '%s\n' "./run_singlecell.sh scatac motif-informed" ;;
    bmmc_motif_agnostic) printf '%s\n' "./run_singlecell.sh bmmc motif-agnostic" ;;
    bmmc_motif_informed) printf '%s\n' "./run_singlecell.sh bmmc motif-informed" ;;
    *) echo "unknown demo: $1" >&2; return 2 ;;
  esac
}

if [ "$#" -eq 0 ]; then
  set -- bulk_motif_agnostic bulk_motif_informed scatac_motif_agnostic scatac_motif_informed bmmc_motif_agnostic bmmc_motif_informed
fi
selected=("$@")
status=0
for id in "${selected[@]}"; do
  command_line="$(demo_command "$id")" || exit 2
  prepare_env "$id"
  dest="$BASE/$id/demo/minimal"
  mkdir -p "$dest/logs"
  echo "started $id env=$BASE/$id $(date -Iseconds)"
  # shellcheck disable=SC2086
  if (
    cd "$dest"
    bash scripts/from_zero_each.sh --only "$id" $command_line
  ) >"$dest/logs/from_zero.log" 2>&1; then
    :
  else
    status=1
  fi
  row="$(tail -n 1 "$dest/logs/from_zero_each.tsv")"
  env_path="$BASE/$id"
  printf '%s\t%s\n' "${row%%$'\t'*}" "$env_path	${row#*$'\t'}" >> "$REPORT"
  release_heavy "$dest"
done
echo "=== independent environments done $(date -Iseconds) report=$REPORT ==="
exit "$status"
