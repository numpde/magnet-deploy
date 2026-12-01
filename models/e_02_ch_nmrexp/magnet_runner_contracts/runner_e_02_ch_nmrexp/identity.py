"""Identify the dependency-light E02 runner protocol and container endpoint."""

RUNNER_REF = "e_02_ch_nmrexp"
RUNNER_CONTRACT_ID = "magnet.e02.sdk-science.v1"
RUNNER_IMAGE_ENVIRONMENT = "E02_RUNNER_IMAGE_REF"
RUNNER_GPU_DEVICE_ENVIRONMENT = "E02_GPU_DEVICE"
RUNNER_SOCKET_NAME = "runner.sock"
RUNNER_SOCKET_PATH = f"/run/magnet/{RUNNER_SOCKET_NAME}"
