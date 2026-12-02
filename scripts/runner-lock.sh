#!/usr/bin/env bash
set -euo pipefail

readonly action="${1:-}"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

[[ "$action" == check || "$action" == write || "$action" == upgrade || "$action" == candidate ]] ||
    fail 'runner lock action must be check, write, upgrade, or candidate'
[[ "$(id -u)" =~ ^[1-9][0-9]*$ && "$(id -g)" =~ ^[1-9][0-9]*$ ]] ||
    fail 'refusing runner lock resolution as root'

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly operator_input="$repo_root/scripts/operator-input.sh"
[[ -f "$operator_input" && ! -L "$operator_input" ]] ||
    fail "expected a regular non-symlink operator input library: $operator_input"
# shellcheck source=scripts/operator-input.sh
source "$operator_input"
runner=''
target=''
resolve_runner_inputs runner target 1 || exit $?
readonly runner target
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
readonly compiler="$repo_root/containers/runner-lock/seed-and-compile.sh"
readonly compose_file="$repo_root/compose/runner-lock.yml"
readonly sdk_constraints="$repo_root/dependencies/provider-core-native.lock"
readonly max_lock_bytes=$((16 * 1024 * 1024))
readonly public_command="make runner/lock/write RUNNER=$runner TARGET=$target"
render_command=$public_command
if [[ "$action" == candidate ]]; then
    render_command="make runner/lock/candidate RUNNER=$runner TARGET=$target"
fi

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

require_repo_file() {
    local path="$1"
    [[ -f "$path" && ! -L "$path" ]] || fail "expected a regular non-symlink repository file: $path"
    local resolved
    resolved="$(realpath -e -- "$path")"
    [[ "$resolved" == "$repo_root/"* ]] || fail "shared runner lock file escapes the repository: $path"
}

[[ -d "$models_root" && ! -L "$models_root" ]] || fail "expected a non-symlink models directory: $models_root"
readonly resolved_models_root="$(realpath -e -- "$models_root")"
[[ "$resolved_models_root" == "$models_root" ]] || fail 'models/ must not resolve outside the repository root'

require_owned_directory "$model_root"
require_owned_directory "$runner_root"
require_owned_directory "$targets_root"
require_owned_directory "$target_root"

# Serialize the fixed Compose project on the runner directory itself. Unlike
# the intent file, this directory is not normally replaced by an atomic editor.
exec 9<"$runner_root"
readonly lock_wait_seconds=600
flock -x -w "$lock_wait_seconds" 9 || fail "runner lock is busy after ${lock_wait_seconds}s: $runner_root"

# Validate mutable inputs after acquiring the operation lock: a queued command
# must not act on facts inspected before another writer completed.
require_owned_directory "$model_root"
require_owned_directory "$runner_root"
require_owned_directory "$targets_root"
require_owned_directory "$target_root"
require_owned_file "$intent"
require_owned_file "$renderer"
require_owned_file "$renderer_ignore"
require_repo_file "$compiler"
require_repo_file "$compose_file"
if [[ -e "$lock" || -L "$lock" ]]; then
    require_owned_file "$lock"
    [[ -s "$lock" ]] || fail "existing runner target lock is empty: $lock"
    [[ "$(stat -c %s -- "$lock")" -le "$max_lock_bytes" ]] ||
        fail "existing runner target lock exceeded ${max_lock_bytes} bytes: $lock"
    [[ "$(sed -n '2p' "$lock")" == "#    $public_command" ]] ||
        fail "existing runner target lock does not belong to RUNNER=$runner TARGET=$target: $lock"
elif [[ "$action" == check || "$action" == upgrade || "$action" == candidate ]]; then
    fail "runner target lock does not exist: $lock"
fi

revision=$(git -C "$repo_root" rev-parse HEAD)
operation=lock
[[ "$action" != check ]] || operation=check
[[ "$action" != candidate ]] || operation=prepare
run=$(python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" begin --operation "$operation" \
    --profile "${runner}-${target}-$action" --engine "$DOCKER_HOST" --revision "$revision" --output lock.json)
stage=''
compose_started=0
publication_committed=0
publish_lock() {
    local digest
    digest=$(sha256sum -- "$rendered")
    printf '{"action":"%s","sha256":"%s"}\n' "$action" "${digest%% *}" > "$run/lock.json"
    python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" complete "$run"
}

cleanup() {
    local status=$?
    local cleanup_failed=0
    trap - EXIT
    if [[ "$compose_started" == 1 ]]; then
        if [[ "$compose_started" == 1 ]] && ! stop_compose; then
            printf '%s\n' "runner lock cleanup failed for Compose project: $project" >&2
            cleanup_failed=1
        fi
    fi
    if [[ "$status" == 0 && "$cleanup_failed" == 1 ]]; then
        status=1
    fi
    if (( status != 0 && cleanup_failed == 0 && compose_started == 0 && publication_committed == 0 )); then
        if ! python3 -B "$repo_root/make/bootstrap/acquisition/tools/work.py" --root "$repo_root" fail "$run" --exit-status "$status"; then
            printf 'Could not publish the settled lock failure; inspect %s.\n' "$run" >&2
        fi
    fi
    exit "$status"
}
trap cleanup EXIT
printf 'Lock operation record: %s\n' "$run" >&2
tmp="$run/inputs"
umask 077
[[ $(stat -c %d -- "$tmp") == $(stat -c %d -- "$(dirname -- "$lock")") ]] || fail 'Cannot publish the lock atomically: tmp and the target lock must share a filesystem.'
readonly intent_snapshot="$tmp/pyproject.toml"
readonly renderer_snapshot="$tmp/Dockerfile.lock"
readonly renderer_ignore_snapshot="$tmp/Dockerfile.lock.dockerignore"
readonly compiler_snapshot="$tmp/seed-and-compile.sh"
readonly compose_snapshot="$tmp/runner-lock.yml"
readonly sdk_constraints_snapshot="$tmp/dependencies/provider-core-native.lock"
readonly lock_snapshot="$tmp/requirements.current"
readonly seed="$tmp/requirements.seed"
readonly rendered="$tmp/requirements.rendered"
readonly build_timeout=15m
readonly resolve_timeout=15m
readonly cleanup_timeout=60s
readonly lock_existed="$([[ -f "$lock" ]] && printf 1 || printf 0)"

mkdir -- "$tmp/dependencies"

# The intent and seed are immutable resolver inputs. Build/config inputs are
# baselined here and must still match before a result can be accepted.
cp -- "$intent" "$intent_snapshot"
cp -- "$renderer" "$renderer_snapshot"
cp -- "$renderer_ignore" "$renderer_ignore_snapshot"
cp -- "$compiler" "$compiler_snapshot"
cp -- "$compose_file" "$compose_snapshot"
require_repo_file "$sdk_constraints"
cp -- "$sdk_constraints" "$sdk_constraints_snapshot"
: > "$seed"
if [[ "$lock_existed" == 1 ]]; then
    cp -- "$lock" "$lock_snapshot"
    if [[ "$action" != upgrade ]]; then
        cp -- "$lock" "$seed"
    fi
fi
# Docker bind-mounts these public inputs individually, regardless of host umask.
chmod 0644 -- "$intent_snapshot" "$seed" "$sdk_constraints_snapshot" ||
    fail 'Cannot make the temporary runner lock inputs readable by the resolver. The current lock was not changed.'
readonly renderer_relative="${renderer#"$repo_root/"}"
# The directory flock coordinates one checkout. Qualifying the daemon-global
# Compose identity prevents another worktree's cleanup from owning our project.
readonly project="magnet-deploy-${checkout_key}-runner-lock-${runner}-${target}"
lock_format=requirements
if [[ "$action" == candidate ]]; then
    lock_format=pylock
fi

runner_compose() {
    local deadline="$1"
    shift
    local status=0 diagnostic="$run/logs/compose-$1.stderr"
    env \
        LOCK_UID="$(id -u)" \
        LOCK_GID="$(id -g)" \
        RUNNER_LOCK_DOCKERFILE="$renderer_relative" \
        RUNNER_LOCK_INTENT="$intent_snapshot" \
        RUNNER_LOCK_SEED="$seed" \
        RUNNER_LOCK_SDK_CONSTRAINTS="$sdk_constraints_snapshot" \
        RUNNER_LOCK_TARGET="$target" \
        RUNNER_LOCK_COMMAND="$render_command" \
        RUNNER_LOCK_FORMAT="$lock_format" \
        timeout --foreground --kill-after=30s "$deadline" \
        docker compose -p "$project" -f "$compose_file" "$@" 2> "$diagnostic" || status=$?
    cat "$diagnostic" >&2
    return "$status"
}

stop_compose() {
    [[ "$compose_started" == 1 ]] || return 0
    runner_compose "$cleanup_timeout" down --remove-orphans >/dev/null || return
    compose_started=0
}

compose_started=1
# Build progress is Compose output, not renderer output. Keep image construction
# as a separate phase so the following stdout stream has one owner and can be
# validated byte-for-byte as the generated lock.
runner_compose "$build_timeout" build runner-lock-renderer >&2
# The container writes only to capped tmpfs. uv also emits the exact lock on
# stdout; cap that host capture independently and retain diagnostics on stderr.
set +e
runner_compose "$resolve_timeout" run --rm --no-deps --no-TTY runner-lock-renderer |
    head -c "$((max_lock_bytes + 1))" > "$rendered"
pipeline_status=("${PIPESTATUS[@]}")
set -e
readonly compose_status="${pipeline_status[0]}"
readonly capture_status="${pipeline_status[1]}"

require_owned_output() {
    [[ -s "$rendered" && ! -L "$rendered" ]] || fail 'lock renderer did not produce one non-empty regular requirements.lock'
    local rendered_bytes
    rendered_bytes="$(stat -c %s -- "$rendered")"
    [[ "$rendered_bytes" -le "$max_lock_bytes" ]] ||
        fail "lock renderer exceeded ${max_lock_bytes} bytes"
    [[ "$(sed -n '2p' "$rendered")" == "#    $render_command" ]] ||
        fail 'lock renderer did not emit the canonical command header'
}
[[ "$(stat -c %s -- "$rendered")" -le "$max_lock_bytes" ]] ||
    fail "lock renderer exceeded ${max_lock_bytes} bytes"
if [[ "$compose_status" != 0 ]]; then exit "$compose_status"; fi
[[ "$capture_status" == 0 ]] || fail 'failed to capture lock renderer output'
require_owned_output

revalidate_checkout() {
    # An editor may atomically replace any input while Docker is active.
    require_owned_directory "$model_root"
    require_owned_directory "$runner_root"
    require_owned_directory "$targets_root"
    require_owned_directory "$target_root"
    require_owned_file "$intent"
    require_owned_file "$renderer"
    require_owned_file "$renderer_ignore"
    require_repo_file "$compiler"
    require_repo_file "$compose_file"
    require_repo_file "$sdk_constraints"
    cmp -s -- "$intent_snapshot" "$intent" || fail "runner intent changed during lock operation: $intent"
    cmp -s -- "$renderer_snapshot" "$renderer" || fail "lock Dockerfile changed during lock operation: $renderer"
    cmp -s -- "$renderer_ignore_snapshot" "$renderer_ignore" ||
        fail "lock Docker ignore changed during lock operation: $renderer_ignore"
    cmp -s -- "$compiler_snapshot" "$compiler" ||
        fail "runner lock compiler changed during lock operation: $compiler"
    cmp -s -- "$compose_snapshot" "$compose_file" ||
        fail "runner lock Compose file changed during lock operation: $compose_file"
    cmp -s -- "$sdk_constraints_snapshot" "$sdk_constraints" ||
        fail "SDK constraints changed during lock operation: $sdk_constraints"
    if [[ "$lock_existed" == 1 ]]; then
        require_owned_file "$lock"
        cmp -s -- "$lock_snapshot" "$lock" || fail "runner lock changed during lock operation: $lock"
    elif [[ -e "$lock" || -L "$lock" ]]; then
        fail "runner lock appeared during lock operation: $lock"
    fi
}
revalidate_checkout

# No checkout mutation follows a failed teardown. This keeps a nonzero write or
# upgrade result synonymous with "the reviewed lock was not published."
if ! stop_compose; then
    printf '%s\n' "runner lock cleanup failed for Compose project: $project" >&2
    exit 1
fi
revalidate_checkout

if [[ "$action" == candidate ]]; then
    if ! python3 -I -B -c 'import sys, tomllib; d = tomllib.load(open(sys.argv[1], "rb")); sys.exit(not (d.get("lock-version") == "1.0" and isinstance(d.get("packages"), list) and d["packages"]))' "$rendered" 2>/dev/null; then
        fail 'Cannot produce the candidate runner lock: the resolver did not return a nonempty pylock 1.0 document. The current lock was not changed.'
    fi
    publish_lock
    cat "${run%.in-progress}/inputs/requirements.rendered"
    exit 0
fi

if [[ "$action" == check ]]; then
    cmp -- "$lock" "$rendered"
    publish_lock
    exit 0
fi

stage="$tmp/published-lock"
install -m 0644 -- "$rendered" "$stage"
# The admitted common filesystem makes publication one atomic rename.
mv -f -- "$stage" "$lock"
publication_committed=1
stage=''
publish_lock
