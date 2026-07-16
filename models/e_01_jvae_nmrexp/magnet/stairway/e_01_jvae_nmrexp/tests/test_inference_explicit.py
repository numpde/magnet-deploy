"""
Explicit real-checkpoint inference from one fixed NMR-only client record.

The checkpoint weights require their matching config.yaml. That config names
the tokenizer inventory used to decode token ids and the NMR mult_vocab.json
and solvent_vocab.json used to encode client labels.

All of these artifacts must come from the same training run because matching
tensor shapes do not guarantee matching token or category meanings. No dataset
or generated fixture is required.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from omegaconf import OmegaConf

from magnet import PATHS
from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput

from magnet.stairway.e_01_jvae_nmrexp.inference import (
    DecodeConfig,
    MoleculeInference,
)

from magnet.utils.files import resolve_path


STAGE_DIR = Path(__file__).resolve().parents[1]
RUN_DIR = STAGE_DIR / "runs/proart/e01_probeG2_10a_surv_sig10_nmr5_from04a-20260705-164240"
CHECKPOINT_PATH = RUN_DIR / "checkpoints/last-epoch=0001-val_loss_avg=0.337886.pt"
RUN_CONFIG_PATH = RUN_DIR / "config.yaml"

CLIENT_JSON = {
    "atom_counts": {"C": 13, "N": 2},
    "nmr": {
        "solvent": "CDCl3",
        "mhz": 400.0,
        "peaks": [
            {
                "shift_lo": 7.28906,
                "shift_hi": 7.44922,
                "integral": 5.0,
                "j_vals": [],
                "multiplicity": "m",
            },
            {
                "shift_lo": 3.16016,
                "shift_hi": 3.23047,
                "integral": 1.0,
                "j_vals": [],
                "multiplicity": "m",
            },
            {
                "shift_lo": 2.93945,
                "shift_hi": 2.99023,
                "integral": 4.0,
                "j_vals": [],
                "multiplicity": "m",
            },
        ],
    },
}


class TestInferenceExplicit(unittest.TestCase):
    def test_inference_without_smiles(self) -> None:
        cfg = OmegaConf.load(RUN_CONFIG_PATH)

        inference = MoleculeInference.from_checkpoint(
            ckpt_path=CHECKPOINT_PATH,
            config_path=RUN_CONFIG_PATH,
            tokenizer_inventory_path=resolve_path(
                path=cfg["x-grimace-token-inventory-path"],
                base=PATHS.DATASETS,
            ),
            nmr_vocab_dir=resolve_path(cfg.nmr_vocab.path, base=PATHS.DATASETS).parent,
            device="cpu",
        )

        output = inference.generate_from_nmr(
            nmr_input=Client1HNmrInput.from_json_dict(CLIENT_JSON),
            decode=DecodeConfig(
                max_new_tokens=4,
                num_return_sequences=1,
                do_sample=False,
                temperature=1.0,
            ),
        )

        self.assertEqual("nmr", output.branch)
        self.assertEqual(1, len(output.candidates))
        self.assertTrue(output.candidates[0].token_ids)


if __name__ == "__main__":
    unittest.main()
