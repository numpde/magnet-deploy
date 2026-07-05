#!/usr/bin/env bash
set -euo pipefail

# Copy the e01 deployment code closure from the research repo into this deploy
# model directory. Checkpoints are intentionally not copied here; they are a
# separate artifact with their own versioning and storage policy.
SRC="${HOME}/repos/magnet/src/magnet"
DST="${HOME}/repos/magnet-deploy/models/e_01_jvae_nmrexp/magnet"

if [[ ! -d "$SRC" ]]; then
    echo "missing source tree: $SRC" >&2
    exit 1
fi

# Recreate the deploy-local package so removed research files cannot linger and
# accidentally become part of the deployed runtime.
echo "reset $DST"
rm -rf "$DST"
mkdir -p "$DST"

copy_file() {
    local rel=$1

    echo "file $rel"
    mkdir -p "$DST/$(dirname "$rel")"
    cp -a "$SRC/$rel" "$DST/$rel"
}

copy_dir() {
    local rel=$1

    echo "dir  $rel"
    mkdir -p "$DST/$(dirname "$rel")"
    cp -a "$SRC/$rel" "$DST/$rel"
}

# Package root and logging boundary used by model modules.
copy_file "__init__.py"
copy_dir "twig2"

# e01 model code and config needed to instantiate a checkpoint-compatible model.
copy_dir "stairway/e_01_jvae_nmrexp/model"
copy_dir "stairway/e_01_jvae_nmrexp/config"

# Input assembly boundary: molecule/NMR preprocessing plus the collator that
# builds the batch shape consumed by SkyTowerModel.encode(...).
copy_file "stairway/e_01_jvae_nmrexp/data/batch_rows.py"
copy_file "stairway/e_01_jvae_nmrexp/data/transform_preprocess_mol.py"
copy_file "stairway/e_01_jvae_nmrexp/data/transform_preprocess_nmr.py"
copy_file "stairway/e_01_jvae_nmrexp/dataloader/batch_contract.py"
copy_file "stairway/e_01_jvae_nmrexp/dataloader/collator.py"

# Repo-general runtime code imported by the model and input assembly boundary.
copy_dir "mol"
copy_dir "tokenizers"
copy_dir "utils"

# Config-referenced tokenizer inventory. The decoder vocabulary must match the
# training run; do not regenerate or substitute this file at deploy time.
copy_file "datasets/grimace_py_token_inventory/tokenizer=grimace-py-0.1.10__sample=all__GrimaceInventoryParams=83e4a34dacb6__InventoryRunConfig=db6322c52202/nmrexp_smiles_only/canon_smiles.json"

# Config-referenced NMR numeric normalization. NMR checkpoints expect these
# learned centers/scales unless their run config explicitly sets the path null.
copy_file "stairway/e_01_jvae_nmrexp/pretrain/nmr_numeric_trafo/data=nmrexp_hq_1h__20260216-185145/20260621-095850__git=7955694c__dirty=0/phase=train__groups=host=pretrain__details=none/nmr_numeric_normalization.json"

# Keep the deploy subtree source/artifact-only; copied research directories may
# contain local interpreter caches from tests and notebooks.
find "$DST" -type d -name __pycache__ -prune -exec rm -rf {} +
find "$DST" -type f -name "*.pyc" -delete

echo "done: $DST"
