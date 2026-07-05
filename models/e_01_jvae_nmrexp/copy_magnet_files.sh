#!/usr/bin/env bash
set -euo pipefail

# Copy the e01 deployment code closure from the research repo into this deploy
# model directory. Checkpoints are intentionally separate artifacts.
SRC="${HOME}/repos/magnet/src/magnet"
DST="${HOME}/repos/magnet-deploy/models/e_01_jvae_nmrexp/magnet"

if [[ ! -d "$SRC" ]]; then
    echo "missing source tree: $SRC" >&2
    exit 1
fi

# Start from an empty package so files removed from the research closure cannot
# linger in deployment and hide missing-copy mistakes.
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

# e01 model code needed to instantiate checkpoint-compatible models. The
# resolved run config belongs with the checkpoint, not in this code closure.
copy_dir "stairway/e_01_jvae_nmrexp/model"

# Input assembly boundary. The collator imports the NMR preprocessor, whose type
# boundary imports the dataset row dataclasses; keep that small import chain
# intact even when deployment provides rows from somewhere other than Polars.
copy_file "stairway/e_01_jvae_nmrexp/data/batch_rows.py"
copy_file "stairway/e_01_jvae_nmrexp/data/dataset.py"
copy_file "stairway/e_01_jvae_nmrexp/data/diagnostics.py"
copy_file "stairway/e_01_jvae_nmrexp/data/transform_preprocess_mol.py"
copy_file "stairway/e_01_jvae_nmrexp/data/transform_preprocess_nmr.py"
copy_file "stairway/e_01_jvae_nmrexp/dataloader/batch_contract.py"
copy_file "stairway/e_01_jvae_nmrexp/dataloader/collator.py"

# Dataset readers reached by the dataset row boundary above. These are copied so
# imports remain honest; checkpoints and deploy callers may still bypass the
# training dataset path entirely.
copy_file "datasets_read/_lazy_dataset.py"
copy_file "datasets_read/nmrexp.py"

# Molecule graph runtime. Avoid copying reference/debug modules that pull in
# undeployed legacy logging packages.
copy_file "mol/__init__.py"
copy_file "mol/mol_and_smiles.py"
copy_file "mol/mol_graph_data.py"
copy_file "mol/pyg_tools.py"

# Tokenizer runtime for the GRIMACE inventory vocabulary and decoder-output law.
copy_file "tokenizers/from_inventory.py"
copy_file "tokenizers/output_token_contract.py"
copy_file "tokenizers/special_token_ids.py"
copy_file "tokenizers/special_tokens.py"

# Repo-general utilities imported by the model, tokenizer, molecule, and input
# assembly paths above.
copy_file "utils/__init__.py"
copy_file "utils/files.py"
copy_file "utils/misc.py"
copy_file "utils/shape.py"
copy_file "utils/timing.py"
copy_file "utils/torch.py"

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
