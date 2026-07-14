#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ "$(id -u)" =~ ^[1-9][0-9]*$ && "$(id -g)" =~ ^[1-9][0-9]*$ ]] ||
    fail 'refusing E01 CUDA checkpoint inference check as root'

readonly gpu_device="${GPU_DEVICE_INPUT:-}"
[[ "${GPU_DEVICE_INPUT_ORIGIN:-}" == 'command line' ]] ||
    fail 'GPU_DEVICE must be supplied explicitly on the Make command line'
[[ "$gpu_device" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
    fail 'GPU_DEVICE must be one NVIDIA GPU UUID (GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx)'
nvidia-smi --query-gpu=uuid --format=csv,noheader | grep -Fxq -- "$gpu_device" ||
    fail "GPU_DEVICE is not present on this host: $gpu_device"
export GPU_DEVICE="$gpu_device"

readonly target_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
exec "$target_root/../../checkpoint-inference-check.sh" cuda13-x86_64
