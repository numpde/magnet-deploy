#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

readonly action="${1:-}"
readonly runner="${RUNNER_INPUT:-}"
readonly target="${TARGET_INPUT:-}"
readonly operator_uid="$(id -u)"
readonly operator_gid="$(id -g)"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

requires_target=0
case "$action" in
    build|check|config|up) requires_target=1 ;;
    status|down) ;;
    *) fail 'runner runtime action must be build, check, config, up, status, or down' ;;
esac
readonly requires_target
[[ "${RUNNER_INPUT_ORIGIN:-}" == 'command line' ]] ||
    fail 'RUNNER must be set on the make command line'
[[ "$runner" =~ ^[a-z0-9][a-z0-9_]*$ ]] ||
    fail 'RUNNER must match ^[a-z0-9][a-z0-9_]*$'
if (( requires_target )); then
    [[ "${TARGET_INPUT_ORIGIN:-}" == 'command line' ]] ||
        fail 'TARGET must be set on the make command line'
    [[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        fail 'TARGET must match ^[a-z0-9][a-z0-9_-]*$'
fi
[[ "$operator_uid" =~ ^[1-9][0-9]*$ && "$operator_gid" =~ ^[1-9][0-9]*$ ]] ||
    fail 'refusing runner runtime operation as root'

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly models_root="$repo_root/models"
readonly model_root="$models_root/$runner"
readonly runner_root="$model_root/runner"
readonly shared_compose="$runner_root/serve.compose.yml"
readonly shared_check_compose="$runner_root/serve-check.compose.yml"
readonly runner_input_check="$runner_root/check-inputs.sh"
readonly project="magnet-deploy-runner-$runner"

require_directory() {
    local path="$1"
    [[ -d "$path" && ! -L "$path" ]] ||
        fail "expected a non-symlink directory: $path"
    [[ "$(realpath -e -- "$path")" == "$models_root"/* ]] ||
        fail "runner path escapes models/: $path"
}

require_file() {
    local path="$1"
    [[ -f "$path" && ! -L "$path" ]] ||
        fail "expected a regular non-symlink file: $path"
    [[ "$(realpath -e -- "$path")" == "$repo_root"/* ]] ||
        fail "runner file escapes the repository: $path"
}

[[ -d "$models_root" && ! -L "$models_root" ]] ||
    fail "expected a non-symlink models directory: $models_root"
[[ "$(realpath -e -- "$models_root")" == "$models_root" ]] ||
    fail 'models/ must not resolve outside the repository root'
require_directory "$model_root"
require_directory "$runner_root"
require_file "$shared_compose"
if [[ "$action" == check ]]; then
    require_file "$shared_check_compose"
    require_file "$runner_input_check"
    [[ -x "$runner_input_check" ]] ||
        fail "runner input check must be executable: $runner_input_check"
fi

revision=''
if (( requires_target )); then
    revision="$(git -C "$repo_root" rev-parse --verify HEAD)"
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail 'Git HEAD is not one full commit id'
fi
readonly revision

target_root=''
target_compose=''
dockerfile=''
image_repository=''
image_ref=''
if (( requires_target )); then
    target_root="$runner_root/targets/$target"
    target_compose="$target_root/serve.compose.yml"
    dockerfile="$target_root/Dockerfile.runner"
    image_repository="magnet-deploy/runner/$runner/$target"
    image_ref="$image_repository:git-$revision"
fi
if (( requires_target )); then
    require_directory "$runner_root/targets"
    require_directory "$target_root"
    require_file "$target_compose"
    require_file "$dockerfile"
    require_file "$dockerfile.dockerignore"
fi
readonly target_root target_compose dockerfile image_repository image_ref

readonly checkout_key="$(
    printf '%s' "$repo_root" | sha256sum | cut -c1-12
)"
readonly check_project="magnet-deploy-$checkout_key-runner-$runner-$target-check"

if [[ "${GPU_DEVICE_INPUT_ORIGIN:-}" == 'command line' ]]; then
    [[ "${GPU_DEVICE_INPUT:-}" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
        fail 'GPU_DEVICE must be one NVIDIA GPU UUID'
    export GPU_DEVICE="${GPU_DEVICE_INPUT}"
fi

acquire_runtime_lock() {
    local runtime_directory="/run/user/$operator_uid"
    local lock_path="$runtime_directory/magnet-deploy-runner-$runner.lock"
    [[ -d "$runtime_directory" && ! -L "$runtime_directory" ]] ||
        fail "expected the private operator runtime directory: $runtime_directory"
    [[ "$(stat -Lc '%u %a' -- "$runtime_directory")" == "$operator_uid 700" ]] ||
        fail "operator runtime directory must be same-UID mode 0700: $runtime_directory"

    # The production project is host-global, so its lock must survive checkout
    # replacement and serialize same-UID operators across all local checkouts.
    (umask 077; : >> "$lock_path")
    [[ -f "$lock_path" && ! -L "$lock_path" ]] ||
        fail "expected a regular non-symlink runtime lock: $lock_path"
    [[ "$(stat -Lc '%u %a' -- "$lock_path")" == "$operator_uid 600" ]] ||
        fail "runtime lock must be same-UID mode 0600: $lock_path"
    exec 9>>"$lock_path"
    flock -x -w 60 9 || fail "runner runtime operation is busy: $runner"
}

case "$action" in
    build|check|up|down) acquire_runtime_lock ;;
esac

run_bounded() {
    local deadline="$1"
    shift
    timeout --foreground --kill-after=30s "$deadline" "$@"
}

compose_target() {
    local deadline="$1"
    shift
    export RUNNER_IMAGE_REF="$image_ref"
    run_bounded "$deadline" \
        docker compose -p "$project" \
        -f "$shared_compose" -f "$target_compose" "$@"
}

compose_down() {
    # Down still parses the shared service definition, but it neither selects
    # nor consumes an image. Supply a valid interpolation value without
    # manufacturing target state that teardown does not need.
    export RUNNER_IMAGE_REF="${image_ref:-magnet-deploy/runner/$runner:teardown-only}"
    run_bounded 2m docker compose -p "$project" -f "$shared_compose" \
        down --volumes --remove-orphans
}

compose_check() {
    local deadline="$1"
    shift
    export RUNNER_IMAGE_REF="$image_ref"
    run_bounded "$deadline" \
        docker compose -p "$check_project" \
        -f "$shared_compose" -f "$target_compose" \
        -f "$shared_check_compose" "$@"
}

runner_containers() {
    local format="$1"
    run_bounded 60s docker ps -a \
        --filter "label=com.docker.compose.project=$project" \
        --filter 'label=com.docker.compose.service=runner' \
        --format "$format"
}

single_runner_image() {
    local observed
    observed="$(runner_containers '{{.Image}}')"
    [[ "$observed" != *$'\n'* ]] ||
        fail "multiple runner service containers exist for project $project"
    printf '%s' "$observed"
}

runner_status() {
    runner_containers '{{.Image}}\t{{.State}}\t{{.Status}}'
}

require_selected_runner_target() {
    local observed
    observed="$(single_runner_image)"
    if [[ -n "$observed" && "$observed" != "$image_repository:"* ]]; then
        fail "runner project uses another target image: $observed"
    fi
}

require_owned_runner_project() {
    local observed
    observed="$(single_runner_image)"
    if [[ -n "$observed" && "$observed" != "magnet-deploy/runner/$runner/"* ]]; then
        fail "runner project has an unexpected image: $observed"
    fi
}

require_current_image() {
    local observed_revision
    observed_revision="$(
        run_bounded 60s docker image inspect \
            --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' \
            "$image_ref"
    )" || fail "missing local runner image: $image_ref"
    [[ "$observed_revision" == "$revision" ]] ||
        fail "runner image revision label does not match Git HEAD: $image_ref"
}

require_clean_checkout() {
    [[ -z "$(git -C "$repo_root" status --porcelain=v1 --untracked-files=all)" ]] ||
        fail 'runner image and serving operations require a clean committed checkout'
}

case "$action" in
    build)
        require_clean_checkout
        run_bounded 6h docker build --pull \
            --build-arg "SOURCE_REVISION=$revision" \
            --file "$dockerfile" \
            --tag "$image_ref" \
            "$repo_root"
        require_current_image
        printf 'built %s\n' "$image_ref"
        ;;
    check)
        require_clean_checkout
        # Model/source/artifact authority belongs to the selected runner. The
        # generic runtime only requires and invokes that local proof boundary.
        "$runner_input_check"
        require_current_image
        # The check project is checkout/runner/target scoped and always torn
        # down. It cannot replace or share the stable production project.
        cleanup_failed_check() {
            local status=$?
            trap - EXIT
            compose_check 2m down --volumes --remove-orphans >/dev/null 2>&1 || true
            exit "$status"
        }
        trap cleanup_failed_check EXIT
        # A prior interrupted check must be removed successfully before its
        # project name or volume can be reused with new committed inputs.
        compose_check 2m down --volumes --remove-orphans
        compose_check 3m up -d --no-build --pull never runner
        runner_container="$(compose_check 60s ps -q runner)"
        [[ -n "$runner_container" && "$runner_container" != *$'\n'* ]] ||
            fail 'check project did not create exactly one runner container'
        compose_check 10m run --rm --no-deps --no-TTY provider-check
        runner_exit_status="$(run_bounded 30s docker wait "$runner_container")"
        [[ "$runner_exit_status" == 72 ]] ||
            fail "runner did not classify provider owner loss: status $runner_exit_status"
        # Success includes bounded teardown. The EXIT trap is only a
        # best-effort fallback that preserves an earlier failure.
        compose_check 2m down --volumes --remove-orphans
        trap - EXIT
        printf 'checked %s\n' "$image_ref"
        ;;
    config)
        compose_target 60s config
        ;;
    up)
        require_clean_checkout
        require_current_image
        require_selected_runner_target
        compose_target 5m up -d --no-build --pull never --remove-orphans
        ;;
    status)
        runner_status
        ;;
    down)
        require_owned_runner_project
        compose_down
        ;;
esac
