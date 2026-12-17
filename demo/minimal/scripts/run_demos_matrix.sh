#!/usr/bin/env bash
# Run the six peer demos: bulk x2 strategies + 4 single-cell strategy paths.
# Peers are independent entry points (any subset is valid).
#
# Usage:
#   ./scripts/run_demos_matrix.sh              # sequential; keep going after a failure
#   ./scripts/run_demos_matrix.sh --parallel   # launch all five at once (heavy)
#   ./scripts/run_demos_matrix.sh --fail-fast  # stop after the first failing peer
#
# Does not wipe data/; use run_demos_only_e2e.sh for a clean-room full reinstall check.
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO="$(cd "$ROOT/../.." && pwd)"
if [ "$(uname -s)" = "Darwin" ]; then
  exec "$REPO/scripts/sync_mcp_tree.sh" --run demo/minimal/scripts/run_demos_matrix.sh "$@"
fi
cd "$ROOT"
mkdir -p logs output

# Batch matrix runs are unattended; single ./run_demo.sh still prompts for runs_root.
export YETI_DEMO_ACCEPT_WORKDIR="${YETI_DEMO_ACCEPT_WORKDIR:-1}"
export YETI_DEMO_ACCEPT_PEER=1

PARALLEL=0
FAIL_FAST=0
for arg in "$@"; do
  case "$arg" in
    --parallel) PARALLEL=1 ;;
    --fail-fast) FAIL_FAST=1 ;;
    -h|--help)
      sed -n '2,9p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

demo_state="${YETI_HOST_STATE_DIR:-$HOME/.cache/yeti-mcp}/demo"
if [ ! -f "$demo_state/logs/setup_summary.json" ]; then
  echo "Run ./setup_demo.sh first." >&2
  exit 1
fi
if [ -x "$HOME/.local/bin/apptainer" ]; then
  export PATH="$HOME/.local/bin:$PATH"
fi

run_peer() {
  local id="$1"
  shift
  local log="logs/e2e_${id}.log"
  echo "=== peer $id start $(date -Iseconds) ===" | tee "$log"
  if "$@" >>"$log" 2>&1; then
    echo "=== peer $id OK $(date -Iseconds) ===" | tee -a "$log"
    return 0
  fi
  echo "=== peer $id FAILED $(date -Iseconds) ===" | tee -a "$log"
  return 1
}

declare -a PEER_IDS=(
  bulk_motif_agnostic
  bulk_motif_informed
  scatac_motif_agnostic
  scatac_motif_informed
  bmmc_motif_agnostic
  bmmc_motif_informed
)

run_bulk_agnostic() {
  run_peer bulk_motif_agnostic ./run_demo.sh motif-agnostic
}

run_bulk_informed() {
  run_peer bulk_motif_informed ./run_demo.sh motif-informed
}

run_scatac_agnostic() {
  run_peer scatac_motif_agnostic ./run_singlecell.sh scatac motif-agnostic
}

run_scatac_informed() {
  run_peer scatac_motif_informed ./run_singlecell.sh scatac motif-informed
}

run_bmmc_agnostic() {
  run_peer bmmc_motif_agnostic ./run_singlecell.sh bmmc motif-agnostic
}

run_bmmc_informed() {
  run_peer bmmc_motif_informed ./run_singlecell.sh bmmc motif-informed
}

FAILURES=0

if [ "$PARALLEL" -eq 1 ]; then
  pids=()
  for id in "${PEER_IDS[@]}"; do
  case "$id" in
    bulk_motif_agnostic) run_bulk_agnostic & pids+=($!) ;;
    bulk_motif_informed) run_bulk_informed & pids+=($!) ;;
    scatac_motif_agnostic) run_scatac_agnostic & pids+=($!) ;;
    scatac_motif_informed) run_scatac_informed & pids+=($!) ;;
    bmmc_motif_agnostic) run_bmmc_agnostic & pids+=($!) ;;
    bmmc_motif_informed) run_bmmc_informed & pids+=($!) ;;
  esac
  done
  for pid in "${pids[@]}"; do
    if ! wait "$pid"; then
      FAILURES=$((FAILURES + 1))
      if [ "$FAIL_FAST" -eq 1 ]; then
        break
      fi
    fi
  done
else
  runners=(run_bulk_agnostic run_bulk_informed run_scatac_agnostic run_scatac_informed run_bmmc_agnostic run_bmmc_informed)
  for runner in "${runners[@]}"; do
    if ! "$runner"; then
      FAILURES=$((FAILURES + 1))
      if [ "$FAIL_FAST" -eq 1 ]; then
        break
      fi
    fi
  done
fi

"$ROOT/.venv/bin/python" "$ROOT/scripts/verify_demo_matrix.py" || FAILURES=$((FAILURES + 1))

if [ "$FAILURES" -ne 0 ]; then
  echo "MATRIX_FAILED peers_or_verify=$FAILURES" >&2
  exit 1
fi
echo "MATRIX_OK"
echo "VERIFICATION_OK"