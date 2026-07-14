from __future__ import annotations

import os
import subprocess

from omegaconf import OmegaConf
import torch

from magnet import PATHS
from magnet.stairway.e_01_jvae_nmrexp.inference import (
    Client1HNmrInput,
    DecodeConfig,
    MoleculeInference,
)
from magnet.stairway.e_01_jvae_nmrexp.tests.test_inference_explicit import (
    CHECKPOINT_PATH,
    CLIENT_JSON,
    RUN_CONFIG_PATH,
)
from magnet.utils.files import resolve_path


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def main() -> None:
    expected_uuid = os.environ.get("EXPECTED_GPU_UUID", "")
    require(expected_uuid.startswith("GPU-"), "missing selected NVIDIA GPU UUID")
    visible_uuids = subprocess.run(
        ["nvidia-smi", "--query-gpu=uuid", "--format=csv,noheader"],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
    ).stdout.splitlines()
    require(visible_uuids == [expected_uuid], f"wrong visible NVIDIA GPUs: {visible_uuids!r}")

    require(str(torch.__version__) == "2.12.0+cu130", f"wrong Torch build: {torch.__version__}")
    require(
        torch.version.cuda == "13.0",
        f"expected Torch CUDA 13.0, got {torch.version.cuda!r}",
    )
    require(torch.cuda.is_available(), "Torch cannot use the selected NVIDIA GPU")
    require(torch.cuda.device_count() == 1, "container must expose exactly one NVIDIA GPU")
    require(torch.cuda.current_device() == 0, "selected NVIDIA GPU is not cuda:0")

    device = torch.device("cuda:0")
    properties = torch.cuda.get_device_properties(device)
    # The copied explicit test owns the fixed client record and artifact paths.
    # Reuse those facts while changing only the target device under test.
    cfg = OmegaConf.load(RUN_CONFIG_PATH)
    inference = MoleculeInference.from_checkpoint(
        ckpt_path=CHECKPOINT_PATH,
        config_path=RUN_CONFIG_PATH,
        tokenizer_inventory_path=resolve_path(
            path=cfg["x-grimace-token-inventory-path"],
            base=PATHS.DATASETS,
        ),
        nmr_vocab_dir=resolve_path(cfg.nmr_vocab.path, base=PATHS.DATASETS).parent,
        device=device,
    )
    wrong_devices = [
        f"{kind}:{name}={value.device}"
        for kind, values in (
            ("parameter", inference.resources.model.named_parameters()),
            ("buffer", inference.resources.model.named_buffers()),
        )
        for name, value in values
        if value.device != device
    ]
    require(not wrong_devices, f"model state is outside cuda:0: {wrong_devices!r}")
    require(torch.cuda.memory_allocated(device) > 0, "checkpoint allocated no CUDA memory")
    output = inference.generate_from_nmr(
        nmr_input=Client1HNmrInput.from_json_dict(CLIENT_JSON),
        decode=DecodeConfig(
            max_new_tokens=4,
            num_return_sequences=1,
            do_sample=False,
            temperature=1.0,
        ),
    )
    torch.cuda.synchronize(device)

    require(output.branch == "nmr", f"expected NMR branch, got {output.branch!r}")
    require(len(output.candidates) == 1, "expected exactly one generated candidate")
    require(bool(output.candidates[0].token_ids), "generated candidate has no token ids")
    driver = subprocess.run(
        ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
    ).stdout.strip()
    print(
        f"CUDA checkpoint inference OK: uuid={expected_uuid}; name={properties.name}; "
        f"capability={properties.major}.{properties.minor}; driver={driver}; "
        f"torch={torch.__version__}; cuda={torch.version.cuda}",
        flush=True,
    )


if __name__ == "__main__":
    main()
