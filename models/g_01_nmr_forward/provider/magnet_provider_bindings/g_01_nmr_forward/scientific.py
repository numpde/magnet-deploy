"""Expose G01 prediction through the SDK's scientific process protocol.

The parent imports the input/result declarations without loading science.
The worker loads the image's verified checkpoint once. The SDK owns dispatch,
serialization, process observation and retirement; G01 owns prediction semantics.
"""

from dataclasses import asdict, dataclass
from enum import auto
from itertools import chain
from pathlib import Path
import os

import provider_core.scientific as sdk
from provider_core.contribution_errors import ErrorCode, ScientificRejection
from magnet.stairway.g_01_nmr_forward.client_input import ForwardInput


@dataclass(frozen=True)
class Prediction:
    """Mirror the pinned predictor's ForwardResult without importing Torch.

    The scientific source is a verified upstream closure. Its result class lives
    in the heavy predict module, so this SDK wire record names its eight fields.
    These native values are not the public API report or its schema identifier.
    """

    projected_atom_mapped_cxsmiles: str
    h_atom_indices: tuple[int, ...]
    h_shifts_ppm: tuple[float, ...]
    h_reported_j_candidates_hz: tuple[tuple[float, ...], ...]
    h_reported_j_count_probabilities: tuple[tuple[float, ...], ...]
    h_multiplicity: tuple[str, ...]
    c_atom_indices: tuple[int, ...]
    c_shifts_ppm: tuple[float, ...]


class RejectionCode(ErrorCode):
    INPUT_REJECTED = auto()


class Inference(sdk.Contribution):
    """Keep the loaded H/C predictor resident across independent SDK calls."""

    def __init__(self, *, device: str) -> None:
        super().__init__()
        self.device = device
        self.inference = None

    def initialize(self, *, assets: sdk.AssetAccess) -> None:
        from omegaconf import OmegaConf
        import torch
        from magnet.stairway.g_01_nmr_forward.predict import ForwardInference

        release = Path("/opt/g01/runner/release")
        inference = ForwardInference.from_checkpoint(
            checkpoint_path=release / "checkpoint.pt",
            config=OmegaConf.load(release / "config.yaml"),
            device=self.device,
        )
        expected = torch.device(self.device)
        if inference.device != expected or any(
            tensor.device != expected
            for tensor in chain(inference.model.parameters(), inference.model.buffers())
        ):
            raise ValueError("Cannot start G01 prediction: the loaded model does not use the selected device.")
        self.inference = inference

    @sdk.operation()
    def predict(self, *, value: ForwardInput) -> Prediction:
        """Predict once; reject unsupported molecules without replaying science."""
        from rdkit import rdBase
        from magnet.stairway.g_01_nmr_forward.predict import ModelInputRejected

        try:
            # RDKit can echo private SMILES. This contribution serializes calls.
            with rdBase.BlockLogs():
                result = self.inference.predict(value)
        except ModelInputRejected as error:
            raise ScientificRejection(
                code=RejectionCode.INPUT_REJECTED,
                message="G01 cannot predict the supplied molecular input with the loaded model.",
            ) from error
        return Prediction(**asdict(result))

    def close(self) -> None:
        self.inference = None


def construct(*, startup: dict) -> Inference:
    """Let the SDK construct the contribution from the selected model settings."""
    # The selected runner target owns its device and Docker device grants.
    return Inference(device=os.environ["G01_DEVICE"], **startup)
