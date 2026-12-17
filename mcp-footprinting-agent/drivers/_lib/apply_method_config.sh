# Source prepare_run's method_config.env over this driver's defaults.
# Direct runs that have no file keep the script defaults.
# Usage (after OUTDIR is known and CLI flags are parsed):
#   source "$HERE/../_lib/apply_method_config.sh" "$OUTDIR"
_mc_outdir="${1:-${OUTDIR:-}}"
if [ -n "${_mc_outdir}" ] && [ -f "${_mc_outdir}/method_config.env" ]; then
  set -a
  # shellcheck disable=SC1091
  source "${_mc_outdir}/method_config.env"
  set +a
fi
unset _mc_outdir
