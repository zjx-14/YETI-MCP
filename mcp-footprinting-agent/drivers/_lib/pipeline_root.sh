# Retired checkout lookup. Independent callers resolve assets next to their
# own driver scripts. This helper does not read PIPELINE_ROOT or
# /benchmark_pipeline.
pipeline_relpath() {
  echo "[mcp] pipeline_relpath is not an independent caller path: ${1}" >&2
  echo "[mcp] stage the asset under drivers/<caller>/ and pass that path. The pipeline checkout is not consulted." >&2
  return 1
}
