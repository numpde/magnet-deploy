#!/usr/bin/env bash
set -euo pipefail

readonly action="${1:-}"
readonly runner="${RUNNER_INPUT:-}"
readonly target="${TARGET_INPUT:-}"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ "$action" == check || "$action" == write ]] || fail 'runner lock action must be check or write'
[[ "${RUNNER_INPUT_ORIGIN:-}" == 'command line' ]] || fail 'RUNNER must be set on the make command line'
[[ "${TARGET_INPUT_ORIGIN:-}" == 'command line' ]] || fail 'TARGET must be set on the make command line'
[[ "$runner" =~ ^[a-z0-9][a-z0-9_]*$ ]] || fail 'RUNNER must match ^[a-z0-9][a-z0-9_]*$'
[[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || fail 'TARGET must match ^[a-z0-9][a-z0-9_-]*$'
[[ "$(id -u)" =~ ^[1-9][0-9]*$ && "$(id -g)" =~ ^[1-9][0-9]*$ ]] ||
    fail 'refusing runner lock resolution as root'

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
read -r repo_digest _ < <(printf '%s' "$repo_root" | sha256sum)
readonly checkout_key="${repo_digest:0:12}"
readonly models_root="$repo_root/models"
readonly model_root="$models_root/$runner"
readonly runner_root="$model_root/runner"
readonly targets_root="$runner_root/targets"
readonly target_root="$targets_root/$target"
readonly intent="$runner_root/pyproject.toml"
readonly renderer="$target_root/Dockerfile.lock"
readonly renderer_ignore="$target_root/Dockerfile.lock.dockerignore"
readonly lock="$target_root/requirements.lock"

require_owned_directory() {
    local path="$1"
    [[ -d "$path" && ! -L "$path" ]] || fail "expected a non-symlink directory: $path"
    local resolved
    resolved="$(realpath -e -- "$path")"
    [[ "$resolved" == "$models_root" || "$resolved" == "$models_root/"* ]] ||
        fail "runner path escapes models/: $path"
}

require_owned_file() {
    local path="$1"
    [[ -f "$path" && ! -L "$path" ]] || fail "expected a regular non-symlink file: $path"
    local resolved
    resolved="$(realpath -e -- "$path")"
    [[ "$resolved" == "$models_root/"* ]] || fail "runner file escapes models/: $path"
}

[[ -d "$models_root" && ! -L "$models_root" ]] || fail "expected a non-symlink models directory: $models_root"
readonly resolved_models_root="$(realpath -e -- "$models_root")"
[[ "$resolved_models_root" == "$models_root" ]] || fail 'models/ must not resolve outside the repository root'

require_owned_directory "$model_root"
require_owned_directory "$runner_root"
require_owned_directory "$targets_root"
require_owned_directory "$target_root"
require_owned_file "$intent"
require_owned_file "$renderer"
require_owned_file "$renderer_ignore"

if [[ -e "$lock" || -L "$lock" ]]; then
    require_owned_file "$lock"
elif [[ "$action" == check ]]; then
    fail "runner target lock does not exist: $lock"
fi

# Serialize the fixed Compose project on the runner directory itself. Unlike
# the intent file, this directory is not normally replaced by an atomic editor.
exec 9<"$runner_root"
flock -x 9

tmp="$(mktemp -d)"
stage=''
compose_started=0
# uv treats an existing output file as the constraint set. Seed it so routine
# check/write operations preserve the reviewed transitive closure; a new target
# still resolves from intent alone.
if [[ -f "$lock" ]]; then
    cp -- "$lock" "$tmp/requirements.lock"
fi
readonly renderer_relative="${renderer#"$repo_root/"}"
# The directory flock coordinates one checkout. Qualifying the daemon-global
# Compose identity prevents another worktree's cleanup from owning our project.
readonly project="magnet-deploy-${checkout_key}-runner-lock-${runner}-${target}"
readonly public_command="make runner/lock/write RUNNER=$runner TARGET=$target"

runner_compose() {
    LOCK_UID="$(id -u)" \
    LOCK_GID="$(id -g)" \
    RUNNER_LOCK_DOCKERFILE="$renderer_relative" \
    RUNNER_LOCK_INTENT="$intent" \
    RUNNER_LOCK_OUTPUT="$tmp" \
    RUNNER_LOCK_TARGET="$target" \
    RUNNER_LOCK_COMMAND="$public_command" \
        docker compose -p "$project" -f "$repo_root/compose/runner-lock.yml" "$@"
}

cleanup() {
    local status=$?
    local cleanup_failed=0
    trap - EXIT
    if [[ "$compose_started" == 1 ]]; then
        if ! runner_compose down --remove-orphans >/dev/null; then
            printf '%s\n' "runner lock cleanup failed for Compose project: $project" >&2
            cleanup_failed=1
        fi
    fi
    if ! rm -rf -- "$tmp"; then
        printf '%s\n' "runner lock cleanup failed for temporary output: $tmp" >&2
        cleanup_failed=1
    fi
    if [[ -n "$stage" ]]; then
        if ! rm -f -- "$stage"; then
            printf '%s\n' "runner lock cleanup failed for staged lock: $stage" >&2
            cleanup_failed=1
        fi
    fi
    if [[ "$status" == 0 && "$cleanup_failed" == 1 ]]; then
        status=1
    fi
    exit "$status"
}
trap cleanup EXIT

compose_started=1
# uv writes the complete generated lock to stdout as well as /out. Keep the
# operator lane readable while retaining resolver diagnostics on stderr.
runner_compose run --build --rm --no-deps runner-lock-renderer >/dev/null

readonly rendered="$tmp/requirements.lock"
require_owned_output() {
    [[ -f "$rendered" && ! -L "$rendered" ]] || fail 'lock renderer did not produce one regular requirements.lock'
    local entry_count
    entry_count="$(find "$tmp" -mindepth 1 -maxdepth 1 -printf x | wc -c)"
    [[ "$entry_count" == 1 ]] || fail 'lock renderer produced unexpected output files'
}
require_owned_output

if [[ "$action" == check ]]; then
    cmp -- "$lock" "$rendered"
    exit 0
fi

stage="$(mktemp "$target_root/.requirements.lock.tmp.XXXXXX")"
install -m 0644 -- "$rendered" "$stage"
# The stage lives beside the lock, so this cannot degrade into a cross-device
# copy: mv publishes it with one rename on every supported coreutils version.
mv -f -- "$stage" "$lock"
stage=''
