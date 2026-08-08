"""
demo_inference_from_clean_input.py

Run an NMR inference request with the bundled JVA‑E checkpoint
without using the provider socket.

Usage:
    python demo_inference_from_clean_input.py [<sample.json>]
    cat sample.json | python demo_inference_from_clean_input.py

The JSON file must conform to the Client1HNmrInput schema
(e.g.  serve-check-input.json in this directory).
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

from omegaconf import OmegaConf
from rdkit import Chem

from magnet import log, PATHS
from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput
from magnet.stairway.e_01_jvae_nmrexp.inference import (
    MoleculeInference,
    DecodeConfig,
)
from magnet.twig2 import HostSession


def canon_or_none(s: str) -> str | None:
    """Return the canonical string if it exists, otherwise None."""
    mol = Chem.MolFromSmiles(s)
    return mol and Chem.MolToSmiles(mol, canonical=True)


def load_inference(device: str = "cpu") -> MoleculeInference:
    """Load the bundled checkpoint + config + tokenizer + NMR vocab."""
    # The run directory that ships with the repo
    RUN_ROOT = (
            PATHS.PACKAGE_ROOT
            / "stairway"
            / "e_01_jvae_nmrexp"
            / "runs"
            / "proart"
            / "e01_probeG2_10a_surv_sig10_nmr5_from04a-20260705-164240"
    )

    ckpt_path = RUN_ROOT / "checkpoints/last-epoch=0001-val_loss_avg=0.337886.pt"
    cfg_path = RUN_ROOT / "config.yaml"

    cfg = OmegaConf.load(cfg_path)

    # Tokenizer inventory and NMR vocab are stored under PATHS.DATASETS
    tokenizer_inventory_path = PATHS.DATASETS / cfg["x-grimace-token-inventory-path"]
    nmr_vocab_dir = (PATHS.DATASETS / cfg.nmr_vocab.path).parent

    return MoleculeInference.from_checkpoint(
        ckpt_path=ckpt_path,
        config_path=cfg_path,
        tokenizer_inventory_path=tokenizer_inventory_path,
        nmr_vocab_dir=nmr_vocab_dir,
        device=device,
    )


def main(sample_json: Path | None) -> None:
    # Load the inference engine
    inference = load_inference()

    # Load the sample JSON – it must match Client1HNmrInput. With no path,
    # stdin is the input so the demo can sit in a pipeline.
    raw = json.loads(
        sys.stdin.read() if sample_json is None else sample_json.read_text()
    )
    client_input = Client1HNmrInput.from_json_dict(raw)

    # Configure generation (tweak if you like)
    cfg = DecodeConfig(
        max_new_tokens=96,
        num_return_sequences=100,
        do_sample=True,
        top_p=0.90,
        temperature=0.9,
    )

    # Run the NMR branch
    result = inference.generate_from_nmr(
        client_input,
        decode=cfg,
        seed=42,
    )

    # Pretty‑print the returned object (it is a dataclass)
    print(
        *[
            f"{canon_or_none(candidate.text)} \t -- \t from {candidate.text}"
            for candidate in result.candidates
        ],
        sep="\n",
    )


if __name__ == "__main__":
    if len(sys.argv) > 2:
        print(f"Usage: {sys.argv[0]} [<sample.json>]", file=sys.stderr)
        sys.exit(1)

    sample_json = None if len(sys.argv) == 1 else Path(sys.argv[1])

    with HostSession(level=logging.INFO) as session:
        session.install(logger_names=("magnet", "transformers"))
        
        log.info(f"Starting")
        main(sample_json)
