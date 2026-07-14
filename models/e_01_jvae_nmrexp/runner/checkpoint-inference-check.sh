#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ $# -eq 1 ]] || fail 'checkpoint inference lifecycle requires one target name'
readonly target="$1"
[[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
    fail 'checkpoint inference target must match ^[a-z0-9][a-z0-9_-]*$'
[[ "$(id -u)" =~ ^[1-9][0-9]*$ && "$(id -g)" =~ ^[1-9][0-9]*$ ]] ||
    fail 'refusing E01 checkpoint inference check as root'

readonly runner_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
readonly target_root="$runner_root/targets/$target"
readonly repo_root="$(realpath -e -- "$runner_root/../../..")"
readonly compose_file="$target_root/checkpoint-inference-check.compose.yml"
[[ -d "$target_root" && ! -L "$target_root" ]] ||
    fail "expected a non-symlink target directory: $target_root"
[[ -f "$compose_file" && ! -L "$compose_file" ]] ||
    fail "expected a regular non-symlink Compose file: $compose_file"

read -r repo_digest _ < <(printf '%s' "$repo_root" | sha256sum)
readonly project="magnet-deploy-${repo_digest:0:12}-e01-${target}-checkpoint-inference-check"
readonly config_timeout=60s
# A cold serialized install can move several GiB. Bound genuine hangs without
# making ordinary weak-link throughput an accidental compatibility requirement.
readonly build_timeout=6h
readonly inference_timeout=10m
readonly cleanup_timeout=60s

# The target lock protects daemon-global build/container state on this host;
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
        printf '%s\n' "checkpoint inference cleanup failed for Compose project: $project" >&2
        [[ "$status" != 0 ]] || status=1
    fi
    exit "$status"
}
trap cleanup EXIT
# If the shell receives an operator/session signal, preserve its conventional
# status and let the EXIT owner perform the same bounded daemon cleanup.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

runner_compose "$config_timeout" config --quiet
runner_compose "$build_timeout" build checkpoint-inference-check
runner_compose "$inference_timeout" run --rm --no-deps --no-TTY checkpoint-inference-check
