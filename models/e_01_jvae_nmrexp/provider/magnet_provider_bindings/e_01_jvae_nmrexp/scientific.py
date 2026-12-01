"""Run the verified E01 model through SDK operations, without a private wire loop."""

from dataclasses import asdict, dataclass
from itertools import chain
from pathlib import Path
import os

import provider_core.scientific as sdk
from provider_core.contribution_errors import ScientificRejection

from magnet.stairway.e_01_jvae_nmrexp.client_input import Client1HNmrInput, Client1HNmrPeak
from magnet_provider.scientific_generation import AcceptedInput, Candidate, DecodeOptions, Generation, RejectionCode


@dataclass(frozen=True)
class NmrInput:
    """Carry E01 facts through JSON; its semantic constructor freezes the mapping."""

    peaks: tuple[Client1HNmrPeak, ...]
    atom_counts: dict[str, int]
    solvent: str
    mhz: float
    smiles: str | None

    def semantic_input(self) -> Client1HNmrInput:
        return Client1HNmrInput(
            peaks=self.peaks, atom_counts=self.atom_counts, solvent=self.solvent,
            mhz=self.mhz, smiles=self.smiles,
        )


@dataclass(frozen=True)
class GenerationRequest:
    value: NmrInput
    decode: DecodeOptions
    seed: int


class Inference(sdk.Contribution):
    """Retain one checkpoint; SDK ownership serializes its global Torch RNG use."""

    def __init__(self, *, device: str) -> None:
        super().__init__()
        self.device = device
        self.inference = None

    def initialize(self, *, assets: sdk.AssetAccess) -> None:
        import torch
        from omegaconf import OmegaConf
        from magnet import PATHS
        from magnet.utils.files import resolve_path
        from magnet.stairway.e_01_jvae_nmrexp.inference import MoleculeInference

        release = Path("/opt/e01/runner/release")
        config = OmegaConf.load(release / "config.yaml")
        inference = MoleculeInference.from_checkpoint(
            ckpt_path=release / "checkpoint.pt",
            config_path=release / "config.yaml",
            tokenizer_inventory_path=resolve_path(config["x-grimace-token-inventory-path"], base=PATHS.DATASETS),
            nmr_vocab_dir=resolve_path(config.nmr_vocab.path, base=PATHS.DATASETS).parent,
            device=self.device,
        )
        expected = torch.device(self.device)
        model = inference.resources.model
        if inference.resources.device != expected or any(
            tensor.device != expected for tensor in chain(model.parameters(), model.buffers())
        ):
            raise ValueError("Cannot start E01 generation: the loaded model does not use the selected device.")
        self.inference = inference

    @sdk.operation()
    def validate(self, *, value: NmrInput) -> AcceptedInput:
        """Reject unrepresentable input before allocating a generation call."""
        self._admit(value)
        return AcceptedInput()

    def _admit(self, value: NmrInput) -> Client1HNmrInput:
        from magnet.stairway.e_01_jvae_nmrexp.inference import ModelInputRejected

        try:
            value = value.semantic_input()
        except (TypeError, ValueError) as error:
            # Correction goes to this input's interpreter, not public FAIL text.
            raise ScientificRejection(RejectionCode.INPUT_REJECTED, "E01 input has invalid scientific field values.") from error
        atom_slots = self.inference.resources.cfg.model.atom_prototypes.slot_count
        if len(value.atom_counts) > 32:
            raise ScientificRejection(RejectionCode.INPUT_REJECTED, "E01 accepts at most 32 element kinds.")
        atom_count = sum(value.atom_counts.values())
        if atom_count > atom_slots:
            raise ScientificRejection(
                RejectionCode.INPUT_REJECTED,
                f"Cannot prepare E01 input: {atom_count} atoms exceed the loaded model's {atom_slots} slots.",
            )
        if len(value.peaks) > 256:
            raise ScientificRejection(RejectionCode.INPUT_REJECTED, "E01 accepts at most 256 peaks.")
        try:
            self.inference.resources.client_nmr_codec.to_model(value)
        except ModelInputRejected as error:
            raise ScientificRejection(RejectionCode.INPUT_REJECTED, "E01 input is not supported by the loaded scientific codec.") from error
        return value

    @sdk.operation()
    def generate(self, *, request: GenerationRequest) -> Generation:
        """Run the original generator once and release only quiescent results."""
        import torch
        from magnet.generation import DecodeConfig

        value = self._admit(request.value)
        candidates = self.inference.generate_from_nmr(
            nmr_input=value, decode=DecodeConfig(**asdict(request.decode)), seed=request.seed,
        )
        if self.inference.resources.device.type == "cuda":
            torch.cuda.synchronize(self.inference.resources.device)
        return Generation(tuple(Candidate(**asdict(candidate)) for candidate in candidates))

    def close(self) -> None:
        self.inference = None


def construct(*, startup: dict) -> Inference:
    # The selected runner target owns its device and Docker device grants.
    return Inference(device=os.environ["E01_DEVICE"], **startup)
