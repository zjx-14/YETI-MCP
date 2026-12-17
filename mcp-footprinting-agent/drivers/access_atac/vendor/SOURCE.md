# ACCESS-ATAC vendor — build vs dev copies

## Production image (recommended)

`access_atac_docker.sif` bakes vendor scripts from **upstream GitHub at Docker build time**:

- Repository: https://github.com/pinellolab/ACCESS-ATAC-seq-deprecated
- Default ref: `main` (override: `ACCESS_ATAC_REF=... bash docker/access_atac/build_docker.sh`)
- Installed paths in image: `/access_atac/vendor/{preprocessing,kmer_bias_model,bias_correction,footprinting}`
- Provenance in image: `/access_atac/vendor/UPSTREAM_COMMIT`, `UPSTREAM_SOURCE`

Build flow:

```bash
# Local (network + Docker)
bash benchmark/pipeline/docker/access_atac/build_docker.sh

# Upload access_atac_docker.tar to cluster

# Cluster (offline)
bash benchmark/pipeline/docker/access_atac/build_sif.sh --from-tar /path/to/access_atac_docker.tar
```

## This directory (`pipelines/access_atac/vendor/`)

Optional **dev/reference** checkout. Not used when building the production tar/SIF.
To test local edits against the pipeline, set:

```bash
export ACCESS_ATAC_VENDOR_DIR=/path/to/your/vendor/checkout
```

Method paper: https://www.biorxiv.org/content/10.1101/2024.12.17.628768v1
