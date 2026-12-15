"""Identify the dependency-light G01 runner protocol and container endpoint."""

RUNNER_REF = "g_01_nmr_forward"
RUNNER_CONTRACT_ID = "magnet.g01.sdk-science.v1"
RUNNER_IMAGE_ENVIRONMENT = "G01_RUNNER_IMAGE_REF"
RUNNER_GPU_DEVICE_ENVIRONMENT = "G01_GPU_DEVICE"
RUNNER_SOCKET_NAME = "runner.sock"
RUNNER_SOCKET_PATH = f"/run/magnet/{RUNNER_SOCKET_NAME}"
