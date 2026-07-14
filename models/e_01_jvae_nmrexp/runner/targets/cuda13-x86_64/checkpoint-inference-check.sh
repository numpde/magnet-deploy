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
readonly repo_root="$(realpath -e -- "$target_root/../../../../..")"
readonly compose_file="$target_root/checkpoint-inference-check.compose.yml"
read -r repo_digest _ < <(printf '%s' "$repo_root" | sha256sum)
readonly project="magnet-deploy-${repo_digest:0:12}-e01-cuda13-checkpoint-inference-check"
readonly config_timeout=60s
# A cold serialized install can move several GiB. Bound genuine hangs without
# making ordinary weak-link throughput an accidental compatibility requirement.
readonly build_timeout=6h
readonly inference_timeout=10m
readonly cleanup_timeout=60s

[[ -f "$compose_file" && ! -L "$compose_file" ]] ||
    fail "expected a regular non-symlink Compose file: $compose_file"

# The target lock protects daemon-global build/container names on this host;
# the checkout digest prevents a second worktree from sharing project state.
exec 9<"$target_root"
flock -x -w 600 9 || fail "checkpoint inference check is busy: $target_root"

runner_compose() {
    local deadline="$1"
    shift
    timeout --foreground --kill-after=30s "$deadline" \
        docker compose -p "$project" -f "$compose_file" "$@"
}

cleanup() {
    local status=$?
    trap - EXIT
    if ! runner_compose "$cleanup_timeout" down --remove-orphans >/dev/null 2>&1; then
        printf '%s\n' "checkpoint-inference-check cleanup failed for Compose project: $project" >&2
        [[ "$status" != 0 ]] || status=1
    fi
    exit "$status"
}
trap cleanup EXIT

runner_compose "$config_timeout" config --quiet
runner_compose "$build_timeout" build checkpoint-inference-check
runner_compose "$inference_timeout" run --rm --no-deps --no-TTY checkpoint-inference-check
