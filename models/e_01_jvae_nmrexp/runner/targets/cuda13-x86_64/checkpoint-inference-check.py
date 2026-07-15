from __future__ import annotations

import os
import subprocess
import sys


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

    # Run the production-shaped session before initializing CUDA in this
    # launcher. The session's heavy child alone owns the loaded model.
    subprocess.run(
        [
            sys.executable,
            "-P",
            "/opt/e01/runner/serving_session_check.py",
            "--device",
            "cuda:0",
        ],
        check=True,
    )

    # These target facts complement the session proof without loading the
    # checkpoint a second time merely to inspect the same model object.
    import torch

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
    driver = subprocess.run(
        ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
    ).stdout.strip()
    print(
        f"CUDA serving session OK: uuid={expected_uuid}; name={properties.name}; "
        f"capability={properties.major}.{properties.minor}; driver={driver}; "
        f"torch={torch.__version__}; cuda={torch.version.cuda}",
        flush=True,
    )


if __name__ == "__main__":
    main()
