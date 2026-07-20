#!/usr/bin/env bash
set -euo pipefail

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ $# -eq 1 ]] || fail 'dependency lock requires one action'
readonly action="$1"
[[ "$action" == check || "$action" == write ]] ||
    fail 'dependency lock action must be check or write'
[[ "$(id -u)" =~ ^[1-9][0-9]*$ && "$(id -g)" =~ ^[1-9][0-9]*$ ]] ||
    fail 'refusing dependency lock resolution as root'

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly intent="$repo_root/pyproject.toml"
readonly lock="$repo_root/requirements.lock"
readonly compose_file="$repo_root/compose/lock.yml"
readonly dockerfile="$repo_root/containers/lock/Dockerfile"
readonly dockerignore="$repo_root/containers/lock/Dockerfile.dockerignore"
readonly max_lock_bytes=$((16 * 1024 * 1024))
readonly lock_wait_seconds=600
readonly config_timeout=60s
readonly build_timeout=15m
readonly resolve_timeout=15m
readonly cleanup_timeout=60s

require_repo_file() {
    local path="$1"
    [[ -f "$path" && ! -L "$path" ]] ||
        fail "expected a regular non-symlink repository file: $path"
    [[ "$(realpath -e -- "$path")" == "$repo_root/"* ]] ||
        fail "dependency lock input escapes the repository: $path"
}

validate_checkout_inputs() {
    local path
    for path in "$intent" "$lock" "$compose_file" "$dockerfile" "$dockerignore"; do
        require_repo_file "$path"
    done
    [[ -s "$lock" ]] || fail "dependency lock is empty: $lock"
    [[ "$(stat -c %s -- "$lock")" -le "$max_lock_bytes" ]] ||
        fail "dependency lock exceeded ${max_lock_bytes} bytes: $lock"
}

validate_checkout_inputs

# Serialize the checkout transaction without inventing a global lock namespace.
# The checkout-qualified Compose project separately owns daemon-global resources.
exec 9<"$repo_root"
flock -x -w "$lock_wait_seconds" 9 ||
    fail "dependency lock is busy after ${lock_wait_seconds}s: $repo_root"
# A queued operation must baseline facts inspected after the previous writer.
validate_checkout_inputs

tmp="$(mktemp -d)"
stage=''
compose_started=0
readonly snapshot_root="$tmp/snapshots"
readonly output_root="$tmp/output"
mkdir -m 0700 -- "$snapshot_root" "$output_root"
readonly intent_snapshot="$snapshot_root/pyproject.toml"
readonly lock_snapshot="$snapshot_root/requirements.lock"
readonly rendered="$output_root/requirements.lock"
readonly compose_snapshot="$snapshot_root/lock.yml"
readonly dockerfile_snapshot="$snapshot_root/Dockerfile"
readonly dockerignore_snapshot="$snapshot_root/Dockerfile.dockerignore"
cp -- "$intent" "$intent_snapshot"
cp -- "$lock" "$lock_snapshot"
cp -- "$lock" "$rendered"
cp -- "$compose_file" "$compose_snapshot"
cp -- "$dockerfile" "$dockerfile_snapshot"
cp -- "$dockerignore" "$dockerignore_snapshot"

read -r repo_digest _ < <(printf '%s' "$repo_root" | sha256sum)
readonly project="magnet-deploy-${repo_digest:0:12}-dependency-lock"

dependency_compose() {
    local deadline="$1"
    shift
    env \
        LOCK_UID="$(id -u)" \
        LOCK_GID="$(id -g)" \
        DEPENDENCY_LOCK_INTENT="$intent_snapshot" \
        timeout --foreground --kill-after=30s "$deadline" \
        docker compose -p "$project" -f "$compose_file" "$@"
}

stop_compose() {
    [[ "$compose_started" == 1 ]] || return 0
    dependency_compose "$cleanup_timeout" down --remove-orphans >/dev/null || return
    compose_started=0
}

discard_tmp() {
    [[ -n "$tmp" ]] || return 0
    rm -rf -- "$tmp" || return
    tmp=''
}

cleanup() {
    local status=$?
    local cleanup_failed=0
    trap - EXIT
    if ! stop_compose; then
        printf '%s\n' "dependency lock cleanup failed for Compose project: $project" >&2
        cleanup_failed=1
    fi
    if ! discard_tmp; then
        printf '%s\n' "dependency lock cleanup failed for temporary output: $tmp" >&2
        cleanup_failed=1
    fi
    if [[ -n "$stage" ]] && ! rm -f -- "$stage"; then
        printf '%s\n' "dependency lock cleanup failed for staged lock: $stage" >&2
        cleanup_failed=1
    fi
    if [[ "$status" == 0 && "$cleanup_failed" == 1 ]]; then
        status=1
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

revalidate_checkout() {
    validate_checkout_inputs
    cmp -s -- "$intent_snapshot" "$intent" ||
        fail "dependency lock input changed during resolution: $intent"
    cmp -s -- "$lock_snapshot" "$lock" ||
        fail "dependency lock input changed during resolution: $lock"
    cmp -s -- "$compose_snapshot" "$compose_file" ||
        fail "dependency lock input changed during resolution: $compose_file"
    cmp -s -- "$dockerfile_snapshot" "$dockerfile" ||
        fail "dependency lock input changed during resolution: $dockerfile"
    cmp -s -- "$dockerignore_snapshot" "$dockerignore" ||
        fail "dependency lock input changed during resolution: $dockerignore"
}

dependency_compose "$config_timeout" config --quiet
compose_started=1
dependency_compose "$build_timeout" build dependency-lock-renderer
dependency_compose "$resolve_timeout" run --rm --no-deps --no-TTY \
    --volume "$output_root:/out" dependency-lock-renderer

[[ -f "$rendered" && ! -L "$rendered" && -s "$rendered" ]] ||
    fail 'dependency lock renderer did not produce one non-empty regular requirements.lock'
[[ "$(stat -c %s -- "$rendered")" -le "$max_lock_bytes" ]] ||
    fail "dependency lock renderer exceeded ${max_lock_bytes} bytes"
[[ "$(sed -n '2p' "$rendered")" == '#    make provider/lock/write' ]] ||
    fail 'dependency lock renderer did not emit the canonical command header'
revalidate_checkout

# No comparison or publication follows failed daemon cleanup.
stop_compose || fail "dependency lock cleanup failed for Compose project: $project"
revalidate_checkout

if [[ "$action" == check ]]; then
    cmp -- "$lock" "$rendered"
    exit 0
fi

stage="$(mktemp "$repo_root/.requirements.lock.tmp.XXXXXX")"
install -m 0644 -- "$rendered" "$stage"
# Finish fallible cleanup before the atomic publication point.
discard_tmp || fail "dependency lock cleanup failed for temporary output: $tmp"
mv -f -- "$stage" "$lock"
stage=''
