"""Expose the verified E02 codec and generation through the SDK process host."""

from dataclasses import asdict, dataclass
from itertools import chain
from pathlib import Path
import os

import provider_core.scientific as sdk
from provider_core.contribution_errors import ScientificRejection

from magnet.stairway.e_02_ch_nmrexp.client_input import ClientNmrInput
from magnet_provider.scientific_generation import AcceptedInput, Candidate, DecodeOptions, Generation, RejectionCode


@dataclass(frozen=True)
class GenerationRequest:
    value: ClientNmrInput
    decode: DecodeOptions
    seed: int


class Inference(sdk.Contribution):
    """Retain the E02 model and leave call admission/retirement to the SDK."""

    def __init__(self, *, device: str) -> None:
        super().__init__()
        self.device = device
        self.inference = None

    def initialize(self, *, assets: sdk.AssetAccess) -> None:
        import torch
        from omegaconf import OmegaConf
        from magnet.stairway.e_02_ch_nmrexp.inference import NmrInference

        release = Path("/opt/e02/runner/release")
        inference = NmrInference.from_checkpoint(
            checkpoint_path=release / "checkpoint.pt",
            config=OmegaConf.load(release / "config.yaml"),
            device=self.device,
        )
        expected = torch.device(self.device)
        if inference.device != expected or any(
            tensor.device != expected
            for tensor in chain(inference.model.parameters(), inference.model.buffers())
        ):
            raise ValueError("Cannot start E02 generation: the loaded model does not use the selected device.")
        self.inference = inference

    @sdk.operation()
    def validate(self, *, value: ClientNmrInput) -> AcceptedInput:
        """Keep loaded vocabulary refusals correctable without running generation."""
        from magnet.stairway.e_02_ch_nmrexp.inference import ModelInputRejected

        if sum(len(spectrum.peaks) for spectrum in value.spectra) > 256:
            raise ScientificRejection(RejectionCode.INPUT_REJECTED, "E02 accepts at most 256 peaks across the supplied spectra.")
        try:
            self.inference.codec.to_model(value)
        except ModelInputRejected as error:
            # Preserve the old refusal boundary without exporting raw-input causes.
            raise ScientificRejection(RejectionCode.INPUT_REJECTED, str(error)) from None
        return AcceptedInput()

    @sdk.operation()
    def generate(self, *, request: GenerationRequest) -> Generation:
        """Preserve original generation and its device-completion boundary."""
        import torch
        from magnet.generation import DecodeConfig

        self.validate(value=request.value)
        candidates = self.inference.generate(
            client_input=request.value, decode=DecodeConfig(**asdict(request.decode)), seed=request.seed,
        )
        if self.inference.device.type == "cuda":
            torch.cuda.synchronize(self.inference.device)
        return Generation(tuple(Candidate(**asdict(candidate)) for candidate in candidates))

    def close(self) -> None:
        self.inference = None


def construct(*, startup: dict) -> Inference:
    # The selected runner target owns its device and Docker device grants.
    return Inference(device=os.environ["E02_DEVICE"], **startup)
