#!/usr/bin/env bash
# Cold-start scPrinter offline cache (no pre-existing scprinter_cache required).
#
# Phases:
#   1. download_scprinter_offline_assets.sh  — lustre-parity URLs/checksums
#   2. layout symlinks, pooch extras, SIF seed, FASTA/GFF indexes, verify
#
# Run on a networked host:
#   - Manual: login node + Apptainer (set SCPRINTER_SIF)
#   - MCP Footprint: bootstrap_scprinter_offline_cache(submit=True) runs in the work directory
#
# Usage:
#   bash bootstrap_scprinter_offline_cache.sh /path/to/scprinter_cache
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PIPELINE_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

CACHE_DIR="${1:-}"
if [[ -z "${CACHE_DIR}" ]]; then
  echo "usage: $0 /path/to/scprinter_cache" >&2
  exit 2
fi
mkdir -p "${CACHE_DIR}"
CACHE_DIR="$(cd "${CACHE_DIR}" && pwd)"

# No image path is assumed. Set SCPRINTER_SIF when this script runs outside the container.
SCPRINTER_SIF="${SCPRINTER_SIF:-}"
SKIP_DOWNLOAD="${SKIP_DOWNLOAD:-0}"
SKIP_INDEX="${SKIP_INDEX:-0}"
FORCE_REBUILD="${FORCE_REBUILD:-0}"

in_scprinter_container () {
  [[ -d /root/.cache/scprinter ]] && [[ -f /.singularity.d/runscript || -n "${APPTAINER_NAME:-}" || -n "${SINGULARITY_NAME:-}" ]]
}

resolve_index_py () {
  if [[ -f "${SCRIPT_DIR}/bootstrap_cache_index.py" ]]; then
    echo "${SCRIPT_DIR}/bootstrap_cache_index.py"
  elif [[ -f "${PIPELINE_ROOT}/pipelines/scprinter/bootstrap_cache_index.py" ]]; then
    echo "${PIPELINE_ROOT}/pipelines/scprinter/bootstrap_cache_index.py"
  else
    echo ""
  fi
}

resolve_probe_py () {
  if [[ -f "${SCRIPT_DIR}/vendor/bulk_encode_scprinter.py" ]]; then
    echo "${SCRIPT_DIR}/vendor/bulk_encode_scprinter.py"
  elif [[ -f "${PIPELINE_ROOT}/pipelines/scprinter/bulk_encode_scprinter.py" ]]; then
    echo "${PIPELINE_ROOT}/pipelines/scprinter/bulk_encode_scprinter.py"
  else
    echo ""
  fi
}

run_scprinter_python () {
  local py="$1"
  shift
  export SCPRINTER_DATA="${CACHE_DIR}"
  if in_scprinter_container; then
    python3 "${py}" "$@"
  else
    if [[ ! -f "${SCPRINTER_SIF}" ]]; then
      echo "[bootstrap] SCPRINTER_SIF missing (Apptainer required off-container): ${SCPRINTER_SIF}" >&2
      exit 3
    fi
    apptainer exec \
      --bind "${CACHE_DIR}:${CACHE_DIR}" \
      --bind "${PIPELINE_ROOT}:${PIPELINE_ROOT}" \
      --bind "$(dirname "${py}"):$(dirname "${py}")" \
      --env "SCPRINTER_DATA=${CACHE_DIR}" \
      "${SCPRINTER_SIF}" \
      python3 "${py}" "$@"
  fi
}

download_if_missing () {
  local url="$1"
  local out="$2"
  local md5="${3:-}"
  if [[ -s "${out}" ]]; then
    echo "[skip] $(basename "${out}")"
    return 0
  fi
  echo "[get ] $(basename "${out}")"
  # shellcheck disable=SC1091
  source "${SCRIPT_DIR}/../_lib/use_system_proxy.sh"
  curl -L --retry 5 --retry-delay 5 --connect-timeout 30 -o "${out}.tmp" "${url}"
  mv "${out}.tmp" "${out}"
  if [[ -n "${md5}" ]]; then
    if command -v md5sum >/dev/null 2>&1; then
      echo "${md5}  ${out}" | md5sum -c -
    elif command -v md5 >/dev/null 2>&1; then
      local got
      got="$(md5 -q "${out}")" || return 1
      if [[ "${got}" != "${md5}" ]]; then
        echo "${out}: FAILED" >&2
        return 1
      fi
      echo "${out}: OK"
    else
      echo "md5sum or md5 is required; checksum verification was not skipped." >&2
      return 1
    fi
  fi
}

cache_complete () {
  local required=(
    TFBS_model_py.pt nucleosome_model_py.pt dispersion_model_py.h5 hg38_bias_v2.h5
    gencode_v41_GRCh38.fa.gz gencode_v41_GRCh38.gff3.gz
    gencode_v41_GRCh38.fa.gz.decomp gencode_v41_GRCh38.fa.gz.decomp.fai
    gencode_v41_GRCh38.gff3.gz.decomp gencode_v41_GRCh38.gff3.gz.decomp.db
  )
  local name
  for name in "${required[@]}"; do
    [[ -e "${CACHE_DIR}/${name}" ]] || return 1
  done
  return 0
}

normalize_layout () {
  echo "== Normalizing lustre-style symlinks =="
  cd "${CACHE_DIR}"
  local fa_canon="GRCh38.primary_assembly.genome.fa.gz"
  if [[ -f gencode_v41_GRCh38.fa.gz && ! -f ${fa_canon} ]]; then
    if [[ -L gencode_v41_GRCh38.fa.gz ]]; then
      rm -f gencode_v41_GRCh38.fa.gz
    else
      mv -f gencode_v41_GRCh38.fa.gz "${fa_canon}"
    fi
  fi
  if [[ -f ${fa_canon} ]]; then
    ln -sfn "${fa_canon}" gencode_v41_GRCh38.fa.gz
  fi

  local gff_canon="gencode.v41.basic.annotation.gff3.gz"
  if [[ -f gencode_v41_GRCh38.gff3.gz && ! -f ${gff_canon} ]]; then
    if [[ -L gencode_v41_GRCh38.gff3.gz ]]; then
      rm -f gencode_v41_GRCh38.gff3.gz
    else
      cp -a gencode_v41_GRCh38.gff3.gz "${gff_canon}"
    fi
  fi
  if [[ -f ${gff_canon} ]]; then
    ln -sfn "${gff_canon}" gencode_v41_GRCh38.gff3.gz
  fi
}

download_pooch_extras () {
  echo "== Pooch registry extras =="
  download_if_missing \
    "https://drive.google.com/uc?export=download&id=1YmRZ3sABLJvv9uj40BY97Rdqyodd852P" \
    "${CACHE_DIR}/JASPAR2022_core_nonredundant.jaspar" \
    "af268b3e9589f52440007b43cba358f8"
  download_if_missing \
    "https://zenodo.org/records/15170402/files/dispersion_model_py_v2.h5" \
    "${CACHE_DIR}/dispersion_model_py_v2.h5" \
    "341a011610c7db9a1418917e359d3169"
  download_if_missing \
    "https://zenodo.org/records/15085406/files/TFBS_0_conv_v2.pt" \
    "${CACHE_DIR}/TFBS_0_conv_v2.pt" \
    "2284373c8c24ac94ff874755a9e18108"
  download_if_missing \
    "https://zenodo.org/records/15085406/files/TFBS_1_conv_v2.pt" \
    "${CACHE_DIR}/TFBS_1_conv_v2.pt" \
    "c7ab928fb61641a5b6b61087db9b055f"
  download_if_missing \
    "https://zenodo.org/records/15103252/files/Tn5_NN_model_py_v2.pt" \
    "${CACHE_DIR}/Tn5_NN_model_py_v2.pt" \
    "5ea6c26fcd54ad2aff3d9705ed54dd3c"
  download_if_missing \
    "https://zenodo.org/records/14194242/files/TFBS_model_cluster_I_py.pt" \
    "${CACHE_DIR}/TFBS_model_model1_py.pt" \
    "7893684aa234df3b58995b212d9a8363"
  download_if_missing \
    "https://github.com/ruochiz/FigRmotifs/raw/main/human_pfms_v4.txt" \
    "${CACHE_DIR}/CisBP_Human_FigR" \
    "333c0c141cc08f5e0bdf23f9eb335db7"
  download_if_missing \
    "https://github.com/ruochiz/FigRmotifs/raw/main/FigR_motifs_bagging_human.txt" \
    "${CACHE_DIR}/CisBP_Human_FigR_Bagging" \
    "3c075c36a05e4dc2e9666d4ad9cb3c85"
  download_if_missing \
    "https://github.com/ruochiz/FigRmotifs/raw/main/human_pfms_v4_meme.txt" \
    "${CACHE_DIR}/CisBP_Human_FigR_meme" \
    "97e96fb17fc015e1d15c76609167606f"
  download_if_missing \
    "https://github.com/ruochiz/FigRmotifs/raw/main/mouse_pfms_v4.txt" \
    "${CACHE_DIR}/CisBP_Mouse_FigR" \
    "f00120636a859a3de49aad1b5e6a8c1c"
  download_if_missing \
    "https://github.com/ruochiz/FigRmotifs/raw/main/FigR_motifs_bagging_mouse.txt" \
    "${CACHE_DIR}/CisBP_Mouse_FigR_Bagging" \
    "e9ff3beff96d066239c0200f5f8940d7"
  download_if_missing \
    "https://github.com/ruochiz/FigRmotifs/raw/main/mouse_pfms_v4_meme.txt" \
    "${CACHE_DIR}/CisBP_Mouse_FigR_meme" \
    "45bdeee2222db8d36182b44acb63dc80"
  download_if_missing \
    "https://github.com/ruochiz/FigRmotifs/raw/main/hg19TSSRanges.txt" \
    "${CACHE_DIR}/TSSRanges_hg19_FigR" \
    "856efa6efbeea92333887e846ce84711"
  download_if_missing \
    "https://github.com/ruochiz/FigRmotifs/raw/main/mm10TSSRanges.txt" \
    "${CACHE_DIR}/TSSRanges_mm10_FigR" \
    "a8af354b72ef45c5f2d0fb48124ead1b"
}

seed_from_sif () {
  echo "== Seeding bundled scPrinter cache files (cp -n) =="
  if in_scprinter_container; then
    cp -n /root/.cache/scprinter/* "${CACHE_DIR}/" 2>/dev/null || true
  else
    if [[ ! -f "${SCPRINTER_SIF}" ]]; then
      echo "[seed] SCPRINTER_SIF missing: ${SCPRINTER_SIF}" >&2
      exit 3
    fi
    apptainer exec --bind "${CACHE_DIR}:${CACHE_DIR}" "${SCPRINTER_SIF}" bash -lc \
      "cp -n /root/.cache/scprinter/* '${CACHE_DIR}/' 2>/dev/null || true"
  fi
  chmod -R g+rwX "${CACHE_DIR}" 2>/dev/null || true
}

build_indexes () {
  if [[ "${SKIP_INDEX}" == "1" ]]; then
    echo "== SKIP_INDEX=1 — skipping FASTA/GFF index build =="
    return 0
  fi
  local idx_py
  idx_py="$(resolve_index_py)"
  if [[ -z "${idx_py}" ]]; then
    echo "[index] bootstrap_cache_index.py not found" >&2
    exit 4
  fi
  echo "== Building decompressed FASTA/GFF indexes =="
  run_scprinter_python "${idx_py}"
}

verify_cache () {
  echo "== Verifying benchmark-required paths =="
  cache_complete || {
    echo "[verify] cache incomplete" >&2
    exit 5
  }
  local probe_py
  probe_py="$(resolve_probe_py)"
  if [[ -n "${probe_py}" ]]; then
    run_scprinter_python "${probe_py}" --probe-only
  fi
}

echo "Cache: ${CACHE_DIR}"
if in_scprinter_container; then
  echo "Runtime: inside scPrinter container"
else
  echo "SIF:     ${SCPRINTER_SIF}"
fi

if [[ "${FORCE_REBUILD}" != "1" ]] && cache_complete; then
  echo "[bootstrap] cache already complete; set FORCE_REBUILD=1 to rerun"
  exit 0
fi

if [[ "${SKIP_DOWNLOAD}" != "1" ]]; then
  bash "${SCRIPT_DIR}/download_scprinter_offline_assets.sh" "${CACHE_DIR}"
else
  echo "== SKIP_DOWNLOAD=1 — skipping Zenodo/EBI bundle =="
fi

normalize_layout
download_pooch_extras
seed_from_sif
build_indexes
verify_cache

echo
echo "Bootstrap complete. Point pipeline [tools.scprinter]:"
echo "  offline_scprinter_cache_dirs = [\"${CACHE_DIR}\"]"
echo "  hg38_bias_v2_source = \"${CACHE_DIR}/hg38_bias_v2.h5\""
echo "  use_scprinter_cache_only = true"
