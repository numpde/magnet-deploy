"""Identify the dependency-light E01 runner protocol and container endpoint."""

RUNNER_REF = "e_01_jvae_nmrexp"
RUNNER_CONTRACT_ID = "magnet.e01.sdk-science.v1"
RUNNER_IMAGE_ENVIRONMENT = "E01_RUNNER_IMAGE_REF"
RUNNER_GPU_DEVICE_ENVIRONMENT = "E01_GPU_DEVICE"
RUNNER_SOCKET_NAME = "runner.sock"
RUNNER_SOCKET_PATH = f"/run/magnet/{RUNNER_SOCKET_NAME}"
