#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

readonly action="${1:-}"
readonly runner="${RUNNER_INPUT:-}"
readonly target="${TARGET_INPUT:-}"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

case "$action" in
    build|check|config|up|status|down) ;;
    *) fail 'runner runtime action must be build, check, config, up, status, or down' ;;
esac
[[ "${RUNNER_INPUT_ORIGIN:-}" == 'command line' ]] ||
    fail 'RUNNER must be set on the make command line'
[[ "$runner" =~ ^[a-z0-9][a-z0-9_]*$ ]] ||
    fail 'RUNNER must match ^[a-z0-9][a-z0-9_]*$'
if [[ "$action" != status ]]; then
    [[ "${TARGET_INPUT_ORIGIN:-}" == 'command line' ]] ||
        fail 'TARGET must be set on the make command line'
    [[ "$target" =~ ^[a-z0-9][a-z0-9_-]*$ ]] ||
        fail 'TARGET must match ^[a-z0-9][a-z0-9_-]*$'
fi
[[ "$(id -u)" =~ ^[1-9][0-9]*$ && "$(id -g)" =~ ^[1-9][0-9]*$ ]] ||
    fail 'refusing runner runtime operation as root'

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly models_root="$repo_root/models"
readonly model_root="$models_root/$runner"
readonly runner_root="$model_root/runner"
readonly shared_compose="$runner_root/serve.compose.yml"
readonly shared_check_compose="$runner_root/serve-check.compose.yml"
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
fi

revision="$(git -C "$repo_root" rev-parse --verify HEAD)"
[[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail 'Git HEAD is not one full commit id'
readonly revision

target_root=''
target_compose=''
dockerfile=''
image_repository=''
image_ref=''
if [[ "$action" != status ]]; then
    target_root="$runner_root/targets/$target"
    target_compose="$target_root/serve.compose.yml"
    dockerfile="$target_root/Dockerfile.runner"
    require_directory "$runner_root/targets"
    require_directory "$target_root"
    require_file "$target_compose"
    require_file "$dockerfile"
    require_file "$dockerfile.dockerignore"
    image_repository="magnet-deploy/runner/$runner/$target"
    image_ref="$image_repository:git-$revision"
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

# The runner directory is stable across generated-file replacement and guards
# daemon-global project/image actions from concurrent checkout commands.
exec 9<"$runner_root"
flock -x -w 60 9 || fail "runner runtime operation is busy: $runner_root"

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

compose_shared() {
    local deadline="$1"
    shift
    export RUNNER_IMAGE_REF="$image_ref"
    run_bounded "$deadline" \
        docker compose -p "$project" -f "$shared_compose" "$@"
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

live_image() {
    run_bounded 60s docker ps -a \
        --filter "label=com.docker.compose.project=$project" \
        --filter 'label=com.docker.compose.service=runner' \
        --format '{{.Image}}'
}

require_selected_live_target() {
    local observed
    observed="$(live_image)"
    [[ "$observed" != *$'\n'* ]] ||
        fail "multiple runner service containers exist for project $project"
    if [[ -n "$observed" && "$observed" != "$image_repository:"* ]]; then
        fail "runner project uses another target image: $observed"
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
        require_current_image
        # The check project is checkout/runner/target scoped and always torn
        # down. It cannot replace or share the stable production project.
        cleanup_check() {
            compose_check 2m down --volumes --remove-orphans >/dev/null 2>&1 || true
        }
        trap cleanup_check EXIT
        cleanup_check
        compose_check 3m up -d --no-build --pull never runner
        runner_container="$(compose_check 60s ps -q runner)"
        [[ -n "$runner_container" && "$runner_container" != *$'\n'* ]] ||
            fail 'check project did not create exactly one runner container'
        compose_check 10m run --rm --no-deps --no-TTY provider-check
        runner_status="$(run_bounded 30s docker wait "$runner_container")"
        [[ "$runner_status" == 72 ]] ||
            fail "runner did not classify provider owner loss: status $runner_status"
        printf 'checked %s\n' "$image_ref"
        ;;
    config)
        compose_target 60s config
        ;;
    up)
        require_clean_checkout
        require_current_image
        require_selected_live_target
        compose_target 5m up -d --no-build --pull never --remove-orphans
        ;;
    status)
        live_image
        ;;
    down)
        require_selected_live_target
        compose_shared 2m down --volumes --remove-orphans
        ;;
esac
