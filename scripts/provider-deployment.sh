#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Own one same-host provider deployment and its selected runner component.
# Make remains the public operator surface; this script owns literal selector
# validation, single-operator serialization, and bounded Docker effects.

readonly action="${1:-}"
readonly runner="${RUNNER_INPUT:-}"
readonly target="${TARGET_INPUT:-}"
readonly dev_local="${PROVIDER_DEV_LOCAL:-0}"
readonly dev_local_ca_input="${DEV_LOCAL_CA_CERTIFICATE_INPUT:-}"
readonly operator_uid="$(id -u)"
readonly operator_gid="$(id -g)"

fail() {
    printf '%s\n' "$*" >&2
    exit 2
}

requires_target=0
case "$action" in
    runner-build|runner-check|check|config|up) requires_target=1 ;;
    status|down) ;;
    *) fail 'deployment action must be runner-build, runner-check, check, config, up, status, or down' ;;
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
    fail 'refusing deployment operation as root'
[[ "$dev_local" == 0 || "$dev_local" == 1 ]] ||
    fail 'provider dev-local selection must be 0 or 1'
if [[ "$dev_local" == 1 ]]; then
    [[ "$action" == config || "$action" == up ]] ||
        fail 'provider dev-local selection is valid only for config or up'
    [[ "${DEV_LOCAL_CA_CERTIFICATE_INPUT_ORIGIN:-}" == 'command line' ]] ||
        fail 'DEV_LOCAL_CA_CERTIFICATE must be set on the make command line'
    [[ "$dev_local_ca_input" == /* ]] ||
        fail 'DEV_LOCAL_CA_CERTIFICATE must be an absolute path'
elif [[ "${DEV_LOCAL_CA_CERTIFICATE_INPUT_ORIGIN:-}" == 'command line' ]]; then
    fail 'DEV_LOCAL_CA_CERTIFICATE requires a provider/serve/dev-local target'
fi

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly models_root="$repo_root/models"
readonly model_root="$models_root/$runner"
readonly runner_root="$model_root/runner"
readonly shared_compose="$runner_root/serve.compose.yml"
readonly shared_check_compose="$runner_root/serve-check.compose.yml"
readonly runner_input_check="$runner_root/check-inputs.sh"
readonly provider_compose="$repo_root/compose/provider.yml"
readonly provider_dev_local_compose="$repo_root/compose/provider-dev-local.yml"
readonly provider_check_compose="$repo_root/compose/provider-check.yml"
readonly provider_config="$repo_root/config/provider.toml"
readonly signing_credential="$repo_root/secrets/provider.signing.private.json"
readonly interpreter_config="$repo_root/secrets/openai-chat-completions.d"
readonly deployment_project="magnet-deploy-provider-$runner"
readonly provider_stop_grace_seconds=600
readonly provider_startup_wait_seconds=120
# Keep the unmeasured operational starting point closed: operators may lower
# the configured drain, but raising it requires review against the outer fence.
readonly provider_maximum_shutdown_drain_seconds=330
export PROVIDER_STOP_GRACE_SECONDS="$provider_stop_grace_seconds"
export PROVIDER_MAXIMUM_SHUTDOWN_DRAIN_SECONDS="$provider_maximum_shutdown_drain_seconds"
export PROVIDER_STARTUP_WAIT_SECONDS="$provider_startup_wait_seconds"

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
if [[ "$action" == runner-check ]]; then
    require_file "$shared_check_compose"
fi
if [[ "$action" =~ ^(runner-check|check)$ ]]; then
    require_file "$runner_input_check"
    [[ -x "$runner_input_check" ]] ||
        fail "runner input check must be executable: $runner_input_check"
fi
if [[ "$action" == check ]]; then
    require_file "$provider_check_compose"
fi
if [[ "$action" =~ ^(check|config|up|status|down)$ ]]; then
    require_file "$provider_compose"
fi
if [[ "$dev_local" == 1 ]]; then
    require_file "$provider_dev_local_compose"
    [[ -f "$dev_local_ca_input" && ! -L "$dev_local_ca_input" ]] ||
        fail "expected a regular non-symlink dev-local CA certificate: $dev_local_ca_input"
fi

dev_local_ca_certificate=''
if [[ "$dev_local" == 1 ]]; then
    dev_local_ca_certificate="$(realpath -e -- "$dev_local_ca_input")"
fi
readonly dev_local_ca_certificate

revision=''
if (( requires_target )); then
    revision="$(git -C "$repo_root" rev-parse --verify HEAD)"
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail 'Git HEAD is not one full commit id'
fi
readonly revision

target_root=''
target_compose=''
runner_dockerfile=''
runner_image_repository=''
runner_image_ref=''
if (( requires_target )); then
    target_root="$runner_root/targets/$target"
    target_compose="$target_root/serve.compose.yml"
    runner_dockerfile="$target_root/Dockerfile.runner"
    runner_image_repository="magnet-deploy/runner/$runner/$target"
    runner_image_ref="$runner_image_repository:git-$revision"
fi
if (( requires_target )); then
    require_directory "$runner_root/targets"
    require_directory "$target_root"
    require_file "$target_compose"
    require_file "$runner_dockerfile"
    require_file "$runner_dockerfile.dockerignore"
fi
readonly target_root target_compose runner_dockerfile runner_image_repository runner_image_ref

readonly provider_image_repository="magnet-deploy/provider"
readonly provider_image_ref="${revision:+$provider_image_repository:git-$revision}"

if [[ "$action" =~ ^(config|up)$ ]]; then
    require_file "$provider_config"
    require_file "$signing_credential"
    [[ -d "$interpreter_config" && ! -L "$interpreter_config" ]] ||
        fail "expected a non-symlink interpreter configuration directory: $interpreter_config"
    [[ "$(realpath -e -- "$interpreter_config")" == "$repo_root"/* ]] ||
        fail "interpreter configuration escapes the repository: $interpreter_config"
fi

readonly checkout_key="$(
    printf '%s' "$repo_root" | sha256sum | cut -c1-12
)"
readonly runner_check_project="magnet-deploy-$checkout_key-runner-$runner-$target-check"
readonly provider_check_project="magnet-deploy-$checkout_key-provider-$runner-$target-check"

if [[ "${GPU_DEVICE_INPUT_ORIGIN:-}" == 'command line' ]]; then
    [[ "${GPU_DEVICE_INPUT:-}" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
        fail 'GPU_DEVICE must be one NVIDIA GPU UUID'
    export GPU_DEVICE="${GPU_DEVICE_INPUT}"
fi

acquire_runtime_lock() {
    local runtime_directory="/run/user/$operator_uid"
    local lock_path="$runtime_directory/magnet-deploy-provider-$runner.lock"
    [[ -d "$runtime_directory" && ! -L "$runtime_directory" ]] ||
        fail "expected the private operator runtime directory: $runtime_directory"
    [[ "$(stat -Lc '%u %a' -- "$runtime_directory")" == "$operator_uid 700" ]] ||
        fail "operator runtime directory must be same-UID mode 0700: $runtime_directory"

    # One designated deployment account owns this stable project across
    # checkouts. Cross-UID arbitration is host administration, not something a
    # caller-created lock file can safely manufacture in a repository script.
    (umask 077; : >> "$lock_path")
    [[ -f "$lock_path" && ! -L "$lock_path" ]] ||
        fail "expected a regular non-symlink runtime lock: $lock_path"
    [[ "$(stat -Lc '%u %a' -- "$lock_path")" == "$operator_uid 600" ]] ||
        fail "runtime lock must be same-UID mode 0600: $lock_path"
    exec 9>>"$lock_path"
    flock -x -w 60 9 || fail "provider deployment operation is busy: $runner"
}

case "$action" in
    runner-check|check|up|down) acquire_runtime_lock ;;
esac

run_bounded() {
    local deadline="$1"
    shift
    timeout --foreground --kill-after=30s "$deadline" "$@"
}

compose_deployment() {
    local deadline="$1"
    shift
    export RUNNER_IMAGE_REF="$runner_image_ref"
    export PROVIDER_IMAGE_REF="$provider_image_ref"
    export PROVIDER_CONFIG_PATH="$provider_config"
    export PROVIDER_SIGNING_CREDENTIAL_PATH="$signing_credential"
    export INTERPRETER_CONFIG_PATH="$interpreter_config"
    local -a compose_files=(
        -f "$shared_compose"
        -f "$target_compose"
        -f "$provider_compose"
    )
    if [[ "$dev_local" == 1 ]]; then
        export DEV_LOCAL_CA_CERTIFICATE_PATH="$dev_local_ca_certificate"
        compose_files+=(-f "$provider_dev_local_compose")
    fi
    run_bounded "$deadline" \
        docker compose -p "$deployment_project" \
        "${compose_files[@]}" "$@"
}

compose_down() {
    # Down still parses the shared service definition, but it neither selects
    # nor consumes an image. Supply a valid interpolation value without
    # manufacturing target state that teardown does not need.
    export RUNNER_IMAGE_REF="${runner_image_ref:-magnet-deploy/runner/$runner:teardown-only}"
    export PROVIDER_IMAGE_REF="$provider_image_repository:teardown-only"
    export PROVIDER_CONFIG_PATH=/dev/null
    export PROVIDER_SIGNING_CREDENTIAL_PATH=/dev/null
    export INTERPRETER_CONFIG_PATH=/tmp
    run_bounded 11m docker compose -p "$deployment_project" -f "$shared_compose" \
        -f "$provider_compose" \
        down --volumes --remove-orphans
}

compose_runner_check() {
    local deadline="$1"
    shift
    export RUNNER_IMAGE_REF="$runner_image_ref"
    run_bounded "$deadline" \
        docker compose -p "$runner_check_project" \
        -f "$shared_compose" -f "$target_compose" \
        -f "$shared_check_compose" "$@"
}

compose_provider_check() {
    local deadline="$1"
    shift
    export RUNNER_IMAGE_REF="$runner_image_ref"
    export PROVIDER_IMAGE_REF="$provider_image_ref"
    run_bounded "$deadline" \
        docker compose -p "$provider_check_project" \
        -f "$shared_compose" -f "$target_compose" \
        -f "$provider_compose" -f "$provider_check_compose" "$@"
}

deployment_status() {
    run_bounded 60s docker ps -a \
        --filter "label=com.docker.compose.project=$deployment_project" \
        --format '{{.Label "com.docker.compose.service"}}\t{{.Image}}\t{{.State}}\t{{.Status}}'
    local provider_container
    provider_container="$(
        run_bounded 60s docker ps \
            --filter "label=com.docker.compose.project=$deployment_project" \
            --filter 'label=com.docker.compose.service=provider' \
            --format '{{.ID}}'
    )"
    if [[ -n "$provider_container" && "$provider_container" != *$'\n'* ]]; then
        if ! run_bounded 30s docker exec "$provider_container" \
            python -P -m magnet_provider.provider_process status; then
            printf '%s\n' 'provider lifecycle record unavailable'
        fi
    fi
}

require_owned_deployment_project() {
    local runner_image_prefix="$1"
    local observed
    observed="$(
        run_bounded 60s docker ps -a \
            --filter "label=com.docker.compose.project=$deployment_project" \
            --format '{{.Label "com.docker.compose.service"}}\t{{.Image}}'
    )" || fail "could not inspect deployment project: $deployment_project"

    local -a entries=()
    mapfile -t entries < <(printf '%s' "$observed")
    local runner_count=0
    local provider_count=0
    local entry service image extra
    for entry in "${entries[@]}"; do
        IFS=$'\t' read -r service image extra <<< "$entry"
        [[ -n "$service" && -n "$image" && -z "${extra:-}" ]] ||
            fail "deployment project contains an invalid service record: $deployment_project"
        case "$service" in
            runner)
                ((runner_count += 1))
                (( runner_count == 1 )) ||
                    fail "deployment project contains multiple runner containers: $deployment_project"
                [[ "$image" == "$runner_image_prefix"* ]] ||
                    fail "deployment project contains an unexpected runner image: $image"
                ;;
            provider)
                ((provider_count += 1))
                (( provider_count == 1 )) ||
                    fail "deployment project contains multiple provider containers: $deployment_project"
                [[ "$image" == "$provider_image_repository:"* ]] ||
                    fail "deployment project contains an unexpected provider image: $image"
                ;;
            *)
                fail "deployment project contains an unknown service: $service"
                ;;
        esac
    done
}

require_current_runner_image() {
    local observed_revision
    observed_revision="$(
        run_bounded 60s docker image inspect \
            --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' \
            "$runner_image_ref"
    )" || fail "missing local runner image: $runner_image_ref"
    [[ "$observed_revision" == "$revision" ]] ||
        fail "runner image revision label does not match Git HEAD: $runner_image_ref"
}

require_current_provider_image() {
    local observed_revision
    observed_revision="$(
        run_bounded 60s docker image inspect \
            --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' \
            "$provider_image_ref"
    )" || fail "missing local provider image: $provider_image_ref"
    [[ "$observed_revision" == "$revision" ]] ||
        fail "provider image revision label does not match Git HEAD: $provider_image_ref"
}

require_clean_checkout() {
    [[ -z "$(git -C "$repo_root" status --porcelain=v1 --untracked-files=all)" ]] ||
        fail 'image and serving operations require a clean committed checkout'
}

case "$action" in
    runner-build)
        require_clean_checkout
        run_bounded 6h docker build --pull \
            --build-arg "SOURCE_REVISION=$revision" \
            --file "$runner_dockerfile" \
            --tag "$runner_image_ref" \
            "$repo_root"
        require_current_runner_image
        printf 'built %s\n' "$runner_image_ref"
        ;;
    runner-check)
        require_clean_checkout
        # Model/source/artifact authority belongs to the selected runner. The
        # generic runtime only requires and invokes that local proof boundary.
        "$runner_input_check"
        require_current_runner_image
        # The check project is checkout/runner/target scoped and always torn
        # down. It cannot replace or share the stable production project.
        cleanup_failed_check() {
            local status=$?
            trap - EXIT
            compose_runner_check 2m down --volumes --remove-orphans >/dev/null 2>&1 || true
            exit "$status"
        }
        trap cleanup_failed_check EXIT
        # A prior interrupted check must be removed successfully before its
        # project name or volume can be reused with new committed inputs.
        compose_runner_check 2m down --volumes --remove-orphans
        compose_runner_check 3m up -d --no-build --pull never runner
        runner_container="$(compose_runner_check 60s ps -q runner)"
        [[ -n "$runner_container" && "$runner_container" != *$'\n'* ]] ||
            fail 'check project did not create exactly one runner container'
        compose_runner_check 10m run --rm --no-deps --no-TTY provider-check
        runner_exit_status="$(run_bounded 30s docker wait "$runner_container")"
        [[ "$runner_exit_status" == 72 ]] ||
            fail "runner did not classify provider owner loss: status $runner_exit_status"
        # Success includes bounded teardown. The EXIT trap is only a
        # best-effort fallback that preserves an earlier failure.
        compose_runner_check 2m down --volumes --remove-orphans
        trap - EXIT
        printf 'checked %s\n' "$runner_image_ref"
        ;;
    check)
        require_clean_checkout
        "$runner_input_check"
        require_current_runner_image
        require_current_provider_image

        fixture_directory="$(mktemp -d)"
        provider_check_configured=0
        cleanup_provider_check() {
            local status=$?
            trap - EXIT
            if (( status != 0 && provider_check_configured )); then
                # Only the fixture and provider are governed by this lane's
                # content-free logging contract. Preserve their bounded facts
                # before teardown; copied model code is deliberately excluded.
                compose_provider_check 60s ps >&2 || true
                compose_provider_check 60s logs --no-color --tail 80 \
                    fixture provider >&2 || true
            fi
            compose_provider_check 11m down --volumes --remove-orphans \
                >/dev/null 2>&1 || true
            rm -rf -- "$fixture_directory"
            exit "$status"
        }
        trap cleanup_provider_check EXIT

        # Initialization retains host ownership. Narrow ACLs grant only the
        # production container identity access to the ephemeral trust material;
        # neither world-readable keys nor a root-owned cleanup path is needed.
        command -v setfacl >/dev/null ||
            fail 'provider check requires the host acl package (setfacl)'
        run_bounded 60s docker run --rm --network none \
            --user "$operator_uid:$operator_gid" \
            --volume "$fixture_directory:/out" \
            --entrypoint python magnet-deploy/python-unit-test:local \
            -P /test-suites/e2e/provider_process_fixture.py init /out
        fixture_files=(
            "$fixture_directory/provider.toml"
            "$fixture_directory/provider.signing.private.json"
            "$fixture_directory/ca-bundle.pem"
            "$fixture_directory/server.crt"
            "$fixture_directory/server.key"
            "$fixture_directory/openai-chat-completions.d/10-fixture.toml"
        )
        setfacl --remove-default -- "$fixture_directory"
        setfacl --remove-all -- \
            "$fixture_directory" \
            "$fixture_directory/openai-chat-completions.d" \
            "${fixture_files[@]}"
        setfacl -m u::rwx,u:65532:--x,g::---,m::--x,o::--- \
            "$fixture_directory"
        setfacl -m u::rwx,u:65532:r-x,g::---,m::r-x,o::--- \
            "$fixture_directory/openai-chat-completions.d"
        setfacl -m u::rw-,u:65532:r--,g::---,m::r--,o::--- \
            "${fixture_files[@]}"

        export PROVIDER_CONFIG_PATH="$fixture_directory/provider.toml"
        export PROVIDER_SIGNING_CREDENTIAL_PATH="$fixture_directory/provider.signing.private.json"
        export INTERPRETER_CONFIG_PATH="$fixture_directory/openai-chat-completions.d"
        export PROVIDER_CHECK_CA_BUNDLE="$fixture_directory/ca-bundle.pem"
        export PROVIDER_CHECK_FIXTURE_DIRECTORY="$fixture_directory"
        provider_check_configured=1

        # A stale project could retain containers or the private UDS volume;
        # successful removal is a precondition for observing this run alone.
        compose_provider_check 11m down --volumes --remove-orphans
        compose_provider_check 2m up -d --no-build --pull never
        fixture_container="$(compose_provider_check 60s ps -q fixture)"
        provider_container="$(compose_provider_check 60s ps -q provider)"
        runner_container="$(compose_provider_check 60s ps -q runner)"
        for observed in "$fixture_container" "$provider_container" "$runner_container"; do
            [[ -n "$observed" && "$observed" != *$'\n'* ]] ||
                fail 'provider check did not create exactly one container per service'
        done

        fixture_status="$(run_bounded 10m docker wait "$fixture_container")"
        [[ "$fixture_status" == 0 ]] ||
            fail "provider check peer exited with status $fixture_status"

        # Normal shutdown must let the provider close its runner ownership.
        # The runner supervisor then reports the already-defined owner-loss
        # status instead of becoming an unobserved orphan.
        compose_provider_check 11m stop provider
        provider_status="$(run_bounded 30s docker wait "$provider_container")"
        [[ "$provider_status" == 0 ]] ||
            fail "provider process exited with status $provider_status"
        runner_status="$(run_bounded 45s docker wait "$runner_container")"
        [[ "$runner_status" == 72 ]] ||
            fail "runner did not classify provider owner loss: status $runner_status"

        compose_provider_check 11m down --volumes --remove-orphans
        rm -rf -- "$fixture_directory"
        trap - EXIT
        printf 'checked %s with %s\n' "$provider_image_ref" "$runner_image_ref"
        ;;
    config)
        compose_deployment 60s config
        ;;
    up)
        require_clean_checkout
        require_current_runner_image
        require_current_provider_image
        require_owned_deployment_project "$runner_image_repository:"
        # Exercise the replacement image's mounted-file parsers and constructors
        # before taking the currently healthy process down. This is advisory:
        # mutable image tags and bind paths are resolved again at replacement.
        compose_deployment 60s run --rm --no-deps --no-TTY provider \
            validate-startup /run/config/magnet-provider/provider.toml \
            --maximum-shutdown-drain-seconds \
            "$provider_maximum_shutdown_drain_seconds"
        # Provider config and credentials are bind-mounted at stable paths and
        # read only at process start. Stop it under the existing Docker fence,
        # then give the replacement its independent startup window. The runner
        # stays up unless normal Compose reconciliation finds that it changed.
        compose_deployment 11m stop provider
        compose_deployment 3m up -d --wait \
            --wait-timeout "$provider_startup_wait_seconds" \
            --no-build --pull never --remove-orphans --force-recreate provider
        ;;
    status)
        deployment_status
        ;;
    down)
        require_owned_deployment_project "magnet-deploy/runner/$runner/"
        compose_down
        ;;
esac
