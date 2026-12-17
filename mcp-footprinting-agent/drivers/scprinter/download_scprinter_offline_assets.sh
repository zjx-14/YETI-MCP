#!/usr/bin/env bash
# Vendored from lustre .../test/scprinter_example/download_scprinter_offline_assets.sh (2026-03-30).
# Download and verify cache assets for offline scPrinter (Zenodo / EBI / GitHub URLs unchanged).
set -euo pipefail

# Usage:
#   bash download_scprinter_offline_assets.sh /path/to/scprinter_cache

CACHE_DIR="${1:-}"
if [[ -z "${CACHE_DIR}" ]]; then
  echo "usage: $0 /path/to/scprinter_cache" >&2
  echo "No cache directory is assumed." >&2
  exit 2
fi
mkdir -p "${CACHE_DIR}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Host or container. Prefer the GNU tools when the image provides them.
# The digest and the two-space manifest line stay the same.
verify_sha256_line() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c -
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 -c -
  else
    echo "sha256sum or shasum is required; checksum verification was not skipped." >&2
    return 1
  fi
}

verify_md5_line() {
  if command -v md5sum >/dev/null 2>&1; then
    md5sum -c -
  elif command -v md5 >/dev/null 2>&1; then
    local line expect path got
    IFS= read -r line || return 1
    expect="${line%% *}"
    path="${line#*  }"
    got="$(md5 -q "${path}")" || return 1
    if [[ "${got}" == "${expect}" ]]; then
      echo "${path}: OK"
      return 0
    fi
    echo "${path}: FAILED" >&2
    return 1
  else
    echo "md5sum or md5 is required; checksum verification was not skipped." >&2
    return 1
  fi
}

download_if_missing () {
  local url="$1"
  local out="$2"
  if [[ -s "${out}" ]]; then
    echo "[skip] $(basename "${out}") already exists"
  else
    echo "[get ] $(basename "${out}")"
    # shellcheck disable=SC1091
    source "${SCRIPT_DIR}/../_lib/use_system_proxy.sh"
    curl -L --retry 5 --retry-delay 5 --connect-timeout 30 -o "${out}" "${url}"
  fi
}

echo "Cache directory: ${CACHE_DIR}"
echo "== Downloading required files =="

# Required for current offline workflow
download_if_missing "http://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_41/GRCh38.primary_assembly.genome.fa.gz" \
  "${CACHE_DIR}/gencode_v41_GRCh38.fa.gz"

download_if_missing "http://ftp.ebi.ac.uk/pub/databases/gencode/Gencode_human/release_41/gencode.v41.basic.annotation.gff3.gz" \
  "${CACHE_DIR}/gencode_v41_GRCh38.gff3.gz"

download_if_missing "https://zenodo.org/records/14194242/files/TFBS_model_py.pt" \
  "${CACHE_DIR}/TFBS_model_py.pt"

download_if_missing "https://zenodo.org/records/14194242/files/nucleosome_model_py.pt" \
  "${CACHE_DIR}/nucleosome_model_py.pt"

download_if_missing "https://zenodo.org/records/14194242/files/dispersion_model_py.h5" \
  "${CACHE_DIR}/dispersion_model_py.h5"

download_if_missing "https://zenodo.org/record/15224770/files/hg38_bias_v2.h5" \
  "${CACHE_DIR}/hg38_bias_v2.h5"

# Optional tutorial archive (needed only when using scp.datasets.BMMCTutorial()).
download_if_missing "https://zenodo.org/records/14164466/files/scprinter_BMMCTutorial.zip" \
  "${CACHE_DIR}/scprinter_BMMCTutorial.zip"

# Extra genome/bias resources from scprinter registry (full list requested).
download_if_missing "https://github.com/ruochiz/FigRmotifs/raw/main/hg38TSSRanges.txt" \
  "${CACHE_DIR}/TSSRanges_hg38_FigR"
download_if_missing "https://zenodo.org/record/7121027/files/ce11Tn5Bias.tar.gz" \
  "${CACHE_DIR}/ce11Tn5Bias.tar.gz"
download_if_missing "https://zenodo.org/record/15224770/files/ce11_bias_v2.h5" \
  "${CACHE_DIR}/ce11_bias_v2.h5"
download_if_missing "https://zenodo.org/record/7121027/files/danRer11Tn5Bias.tar.gz" \
  "${CACHE_DIR}/danRer11Tn5Bias.tar.gz"
download_if_missing "https://zenodo.org/record/15224770/files/danRer11_bias_v2.h5" \
  "${CACHE_DIR}/danRer11_bias_v2.h5"
download_if_missing "https://zenodo.org/record/7121027/files/dm6Tn5Bias.tar.gz" \
  "${CACHE_DIR}/dm6Tn5Bias.tar.gz"
download_if_missing "https://zenodo.org/record/15224770/files/dm6_bias_v2.h5" \
  "${CACHE_DIR}/dm6_bias_v2.h5"
download_if_missing "https://zenodo.org/record/15224770/files/hg19_bias_v2.h5" \
  "${CACHE_DIR}/hg19_bias_v2.h5"
download_if_missing "https://github.com/Boyle-Lab/Blacklist/raw/master/lists/hg38-blacklist.v2.bed.gz" \
  "${CACHE_DIR}/hg38-blacklist.v2.bed.gz"
download_if_missing "https://zenodo.org/record/7121027/files/hg38Tn5Bias.tar.gz" \
  "${CACHE_DIR}/hg38Tn5Bias.tar.gz"
download_if_missing "https://zenodo.org/record/7121027/files/mm10Tn5Bias.tar.gz" \
  "${CACHE_DIR}/mm10Tn5Bias.tar.gz"
download_if_missing "https://zenodo.org/record/15224770/files/mm10_bias_v2.h5" \
  "${CACHE_DIR}/mm10_bias_v2.h5"
download_if_missing "https://zenodo.org/records/14164466/files/mm39Tn5Bias.h5" \
  "${CACHE_DIR}/mm39Tn5Bias.h5"
download_if_missing "https://zenodo.org/record/15224770/files/mm39_bias_v2.h5" \
  "${CACHE_DIR}/mm39_bias_v2.h5"
download_if_missing "https://zenodo.org/record/7121027/files/panTro6Tn5Bias.tar.gz" \
  "${CACHE_DIR}/panTro6Tn5Bias.tar.gz"
download_if_missing "https://zenodo.org/record/15224770/files/panTro6_bias_v2.h5" \
  "${CACHE_DIR}/panTro6_bias_v2.h5"
download_if_missing "https://zenodo.org/record/7121027/files/sacCer3Tn5Bias.tar.gz" \
  "${CACHE_DIR}/sacCer3Tn5Bias.tar.gz"
download_if_missing "https://zenodo.org/record/15224770/files/sacCer3_bias_v2.h5" \
  "${CACHE_DIR}/sacCer3_bias_v2.h5"

echo
echo "== Verifying checksums =="

# sha256 files
echo "4fac949d7021cbe11117ddab8ec1960004df423d672446cadfbc8cca8007e228  ${CACHE_DIR}/gencode_v41_GRCh38.fa.gz" | verify_sha256_line
echo "b82a655bdb736ca0e463a8f5d00242bedf10fa88ce9d651a017f135c7c4e9285  ${CACHE_DIR}/gencode_v41_GRCh38.gff3.gz" | verify_sha256_line

# md5 files
echo "5bd79a9c4f3374241a6f4341eb39fe2c  ${CACHE_DIR}/TFBS_model_py.pt" | verify_md5_line
echo "fc58e8698b1f869b67b2c1b7b4398b3b  ${CACHE_DIR}/nucleosome_model_py.pt" | verify_md5_line
echo "cbd6cefed73f36aaf121aa73f2d2b658  ${CACHE_DIR}/dispersion_model_py.h5" | verify_md5_line
echo "c56f03c32bc793bf2a5cf23d4f66f20e  ${CACHE_DIR}/hg38_bias_v2.h5" | verify_md5_line
echo "d9027cf73b558d03276483384ddad88c  ${CACHE_DIR}/scprinter_BMMCTutorial.zip" | verify_md5_line
echo "1544c730295e883da1576633beb9b87a  ${CACHE_DIR}/TSSRanges_hg38_FigR" | verify_md5_line
echo "10d8d17f94f695c06c0f66968f67b55b  ${CACHE_DIR}/ce11Tn5Bias.tar.gz" | verify_md5_line
echo "95a545d9acfc6121bf40f6330e74fd03  ${CACHE_DIR}/ce11_bias_v2.h5" | verify_md5_line
echo "8d4fe94ccbde141f6edefc1f0ce36c10  ${CACHE_DIR}/danRer11Tn5Bias.tar.gz" | verify_md5_line
echo "4da32a3f73dbca46bf4528138e3b5ad0  ${CACHE_DIR}/danRer11_bias_v2.h5" | verify_md5_line
echo "7f256a41b7232bd5c3389b0e190d9788  ${CACHE_DIR}/dm6Tn5Bias.tar.gz" | verify_md5_line
echo "c69a893ad99157223e880714af46c6fb  ${CACHE_DIR}/dm6_bias_v2.h5" | verify_md5_line
echo "013ca480e6a7d3f541ef2404ee56a3c7  ${CACHE_DIR}/hg19_bias_v2.h5" | verify_md5_line
echo "83fe6bf8187a64dee8079b80f75ba289  ${CACHE_DIR}/hg38-blacklist.v2.bed.gz" | verify_md5_line
echo "89f205e6be682b15f87a2c2cc00e8cbd  ${CACHE_DIR}/hg38Tn5Bias.tar.gz" | verify_md5_line
echo "901b928946b65e7bfba3a93e085f19f0  ${CACHE_DIR}/mm10Tn5Bias.tar.gz" | verify_md5_line
echo "29473ec7d3108683d90b92a783704cf0  ${CACHE_DIR}/mm10_bias_v2.h5" | verify_md5_line
echo "1782f01f170982ea595228f7820f1d17  ${CACHE_DIR}/mm39Tn5Bias.h5" | verify_md5_line
echo "36520483892ea158c0c4a1d672a4827c  ${CACHE_DIR}/mm39_bias_v2.h5" | verify_md5_line
echo "ba208a4cdc2e1fc09d66cac44e85e001  ${CACHE_DIR}/panTro6Tn5Bias.tar.gz" | verify_md5_line
echo "146d1d8213cb3b42159e6bdad2959945  ${CACHE_DIR}/panTro6_bias_v2.h5" | verify_md5_line
echo "ed811aabe1ffa4bdb1520d4b25ee9289  ${CACHE_DIR}/sacCer3Tn5Bias.tar.gz" | verify_md5_line
echo "a5e8c0162be0152c75e0af20125b9e42  ${CACHE_DIR}/sacCer3_bias_v2.h5" | verify_md5_line

echo
echo "All downloads/checks complete."
