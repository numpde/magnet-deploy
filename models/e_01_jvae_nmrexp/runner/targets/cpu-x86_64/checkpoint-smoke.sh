#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ "$(id -u)" =~ ^[1-9][0-9]*$ && "$(id -g)" =~ ^[1-9][0-9]*$ ]] ||
    fail 'refusing E01 CPU checkpoint smoke as root'

readonly target_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")")"
readonly repo_root="$(realpath -e -- "$target_root/../../../../..")"
readonly compose_file="$target_root/checkpoint-smoke.compose.yml"
read -r repo_digest _ < <(printf '%s' "$repo_root" | sha256sum)
readonly project="magnet-deploy-${repo_digest:0:12}-e01-cpu-checkpoint-smoke"
readonly build_timeout=20m
readonly smoke_timeout=10m
readonly cleanup_timeout=60s

[[ -f "$compose_file" && ! -L "$compose_file" ]] ||
    fail "expected a regular non-symlink Compose file: $compose_file"

# The target-directory lock and checkout-qualified project keep daemon-global
# image/container names from crossing concurrent commands or worktrees.
exec 9<"$target_root"
flock -x -w 600 9 || fail "checkpoint smoke is busy: $target_root"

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
        printf '%s\n' "checkpoint-smoke cleanup failed for Compose project: $project" >&2
        [[ "$status" != 0 ]] || status=1
    fi
    exit "$status"
}
trap cleanup EXIT

runner_compose "$build_timeout" config --quiet
runner_compose "$build_timeout" build checkpoint-smoke
runner_compose "$smoke_timeout" run --rm --no-deps --no-TTY checkpoint-smoke
