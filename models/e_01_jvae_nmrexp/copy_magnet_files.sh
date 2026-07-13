#!/usr/bin/env bash
set -euo pipefail

# Copy the e01 inference closure and its pinned CPU smoke-test artifacts from
# the research repo into this deploy model directory.
SRC="${HOME}/repos/magnet/src/magnet"
DST="${HOME}/repos/magnet-deploy/models/e_01_jvae_nmrexp/magnet"

# The staged tree must still be importable as `magnet`; keeping it beside the
# destination also guarantees that the final rename stays on one filesystem.
STAGE="$(dirname "$DST")/.magnet.stage.$$"
TMP="${STAGE}/magnet"

# These names are stable across invocations so writers share one lock and a new
# process can recover the saved tree after a hard kill during cutover.
OLD="${DST}.old"
LOCK="/tmp/magnet-deploy-e01-copy-${UID}.lock"

RUN_REL="stairway/e_01_jvae_nmrexp/runs/proart/e01_probeG2_10a_surv_sig10_nmr5_from04a-20260705-164240"
NMR_VOCAB_REL="datasets/nmrexp/jslots=8__maxbad=1000__trace=0__v1/20260205-195935"

exec 9>"$LOCK"
flock 9

# EXIT traps cannot run after SIGKILL, so recover a tree stranded between the
# two cutover renames before validating another candidate.
if [[ ! -e "$DST" && -e "$OLD" ]]; then
    mv "$OLD" "$DST"
    echo "recovered $DST" >&2
fi

if [[ ! -d "$SRC" ]]; then
    echo "missing source tree: $SRC" >&2
    exit 1
fi

copy_files=()
copy_dirs=()

add_file() {
    copy_files+=("$1")
}

add_dir() {
    copy_dirs+=("$1")
}

# Package root and logging boundary used by model modules.
add_file "__init__.py"
add_dir "twig2"

# e01 code needed to instantiate the checkpoint-compatible model.
add_dir "stairway/e_01_jvae_nmrexp/model"
add_file "stairway/e_01_jvae_nmrexp/inference.py"

# Input assembly imported by inference. `transform_grimace` reaches the dataset
# row and batch contracts at import time even though this test supplies JSON.
add_file "stairway/e_01_jvae_nmrexp/data/dataset.py"
add_file "stairway/e_01_jvae_nmrexp/data/diagnostics.py"
add_file "stairway/e_01_jvae_nmrexp/data/molecule_inputs.py"
add_file "stairway/e_01_jvae_nmrexp/data/nmr_schema.py"
add_file "stairway/e_01_jvae_nmrexp/data/transform_grimace.py"
add_file "stairway/e_01_jvae_nmrexp/data/transform_preprocess_mol.py"
add_file "stairway/e_01_jvae_nmrexp/dataloader/batch_contract.py"

# Fixed NMR-only real-checkpoint smoke test for this deploy closure.
add_file "stairway/e_01_jvae_nmrexp/tests/test_inference_explicit.py"

# Dataset modules reached at import time by the NMR client and row boundaries.
add_file "datasets_read/_lazy_dataset.py"
add_file "datasets_read/cat_vocab.py"
add_file "datasets_read/nmrexp.py"

# Device transfer used by the NMR inference branch.
add_file "engine/__init__.py"
add_file "engine/device_batches.py"

# Molecule graph runtime. Avoid copying reference/debug modules that pull in
# undeployed legacy logging packages.
add_file "mol/__init__.py"
add_file "mol/mol_and_smiles.py"
add_file "mol/mol_graph_data.py"
add_file "mol/pyg_tools.py"

# Tokenizer runtime for the GRIMACE inventory vocabulary and decoder-output law.
add_file "tokenizers/from_inventory.py"
add_file "tokenizers/output_token_contract.py"
add_file "tokenizers/special_token_ids.py"
add_file "tokenizers/special_tokens.py"

# Utilities imported by model, tokenizer, molecule, and inference paths above.
add_file "utils/__init__.py"
add_file "utils/files.py"
add_file "utils/misc.py"
add_file "utils/shape.py"
add_file "utils/timing.py"
add_file "utils/torch.py"

# Config-referenced tokenizer inventory. The decoder vocabulary must match the
# training run; do not regenerate or substitute this file at deploy time.
add_file "datasets/grimace_py_token_inventory/tokenizer=grimace-py-0.1.10__sample=all__GrimaceInventoryParams=83e4a34dacb6__InventoryRunConfig=db6322c52202/nmrexp_smiles_only/canon_smiles.json"

# Client labels must use the exact categorical ids learned by the checkpoint.
add_file "$NMR_VOCAB_REL/mult_vocab.json"
add_file "$NMR_VOCAB_REL/solvent_vocab.json"

# Config-referenced NMR numeric normalization. NMR checkpoints expect these
# learned centers/scales unless their run config explicitly sets the path null.
add_file "stairway/e_01_jvae_nmrexp/pretrain/nmr_numeric_trafo/data=nmrexp_hq_1h__20260216-185145/20260621-095850__git=7955694c__dirty=0/phase=train__groups=host=pretrain__details=none/nmr_numeric_normalization.json"

# Pinned artifacts exercised by the copied inference test.
add_file "$RUN_REL/config.yaml"
add_file "$RUN_REL/checkpoints/last-epoch=0001-val_loss_avg=0.337886.pt"

for rel in "${copy_files[@]}"; do
    if [[ ! -f "$SRC/$rel" ]]; then
        echo "missing source file: $SRC/$rel" >&2
        exit 1
    fi
done

for rel in "${copy_dirs[@]}"; do
    if [[ ! -d "$SRC/$rel" ]]; then
        echo "missing source dir: $SRC/$rel" >&2
        exit 1
    fi
done

# Start from an empty package so files removed from the research closure cannot
# linger in deployment and hide missing-copy mistakes.
echo "stage $TMP"
rm -rf "$STAGE"
mkdir -p "$TMP"
old_saved=0
new_installed=0

cleanup() {
    local status=$?

    if [[ $status -ne 0 ]]; then
        if [[ $new_installed -eq 1 ]]; then
            rm -rf "$DST"
        fi

        if [[ $old_saved -eq 1 ]]; then
            mv "$OLD" "$DST"
            echo "restored $DST" >&2
        fi
    fi

    rm -rf "$STAGE" "$OLD"
    exit "$status"
}

trap cleanup EXIT

copy_file() {
    local rel=$1

    echo "file $rel"
    mkdir -p "$TMP/$(dirname "$rel")"
    cp -a "$SRC/$rel" "$TMP/$rel"
}

copy_dir() {
    local rel=$1

    echo "dir  $rel"
    mkdir -p "$TMP/$(dirname "$rel")"
    cp -a "$SRC/$rel" "$TMP/$rel"
}

smoke_inference() {
    echo "smoke inference"

    # Safe-path mode prevents the caller's checkout from shadowing the staged
    # package and producing a false-positive deployment test.
    PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$STAGE" \
        python3 -P -m unittest \
        magnet.stairway.e_01_jvae_nmrexp.tests.test_inference_explicit -v
}

for rel in "${copy_files[@]}"; do
    copy_file "$rel"
done

for rel in "${copy_dirs[@]}"; do
    copy_dir "$rel"
done

# Keep the deploy subtree source/artifact-only; copied research directories may
# contain local interpreter caches from tests and notebooks.
find "$TMP" -type d -name __pycache__ -prune -exec rm -rf {} +
find "$TMP" -type f -name "*.pyc" -delete
smoke_inference

echo "replace $DST"
rm -rf "$OLD"
if [[ -e "$DST" ]]; then
    mv "$DST" "$OLD"
    old_saved=1
fi
mv "$TMP" "$DST"
new_installed=1
trap - EXIT
rm -rf "$STAGE" "$OLD"

echo "done: $DST"
