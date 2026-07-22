#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

# Own provider-stack executable identity and named provider deployments.
# Make remains the public operator surface; this script owns action-specific
# input requirements, serialization of deployment mutations and per-target
# checks, and bounded Docker effects.

readonly action="${1:-}"
readonly localhost="${PROVIDER_LOCALHOST:-0}"
localhost_ca_input=''
readonly operator_uid="$(id -u)"
readonly operator_gid="$(id -g)"

fail() {
    printf '%s\n' "$@" >&2
    exit 2
}

# Script-owned contract failures use status 2. Deployment orchestration keeps
# the command status so interruption, timeout, and engine failure remain
# distinct to the calling shell while stage-specific context is best-effort.
exit_external_failure() {
    local status=$1
    shift
    printf '%s\n' "$@" >&2 || true
    exit "$status"
}

is_cancellation_status() {
    local status=$1
    (( status == 130 || status == 143 ))
}

preserve_diagnostic_cancellation() {
    local status=$1
    shift
    is_cancellation_status "$status" || return 0
    exit_external_failure "$status" "$@"
}

requires_runner=1
requires_deployment=0
requires_target=0
composes_target_runtime=0
uses_provider_input_identity=0
uses_docker=1
# Runtime and resilience use one provider-check topology, fixture-secret
# contract, and Compose project. Resilience adds only the fixture's
# outage-and-recovery proof.
provider_check_variant=0
log_service=''
# Define each action's common selectors and Docker/runtime effects once so
# unused selector inputs fail before effects.
case "$action" in
    init)
        requires_deployment=1
        requires_runner=0
        uses_docker=0
        ;;
    list)
        requires_runner=0
        uses_docker=0
        ;;
    provider-build)
        requires_runner=0
        uses_provider_input_identity=1
        ;;
    runner-build) requires_target=1 ;;
    runner-check)
        requires_target=1
        composes_target_runtime=1
        ;;
    check|resilience-check)
        requires_target=1
        composes_target_runtime=1
        uses_provider_input_identity=1
        provider_check_variant=1
        ;;
    config|up)
        requires_deployment=1
        requires_target=1
        composes_target_runtime=1
        uses_provider_input_identity=1
        ;;
    status|down)
        requires_deployment=1
        requires_runner=0
        ;;
    provider-logs)
        requires_deployment=1
        requires_runner=0
        log_service=provider
        ;;
    runner-logs)
        requires_deployment=1
        requires_runner=0
        log_service=runner
        ;;
    *) fail 'deployment action must be init, list, provider-build, runner-build, runner-check, check, resilience-check, config, up, status, provider-logs, runner-logs, or down' ;;
esac
readonly requires_deployment requires_runner requires_target composes_target_runtime
readonly uses_provider_input_identity uses_docker provider_check_variant log_service
readonly uses_image_inputs=$((requires_target || uses_provider_input_identity))
if (( ! requires_deployment )) && [[ "${DEPLOYMENT_INPUT_ORIGIN:-}" == 'command line' ]]; then
    fail "DEPLOYMENT is not an input to deployment action '$action'"
fi
if (( ! requires_runner )) && [[ "${RUNNER_INPUT_ORIGIN:-}" == 'command line' ]]; then
    fail "RUNNER is not an input to deployment action '$action'"
fi
if (( ! requires_target )) && [[ "${TARGET_INPUT_ORIGIN:-}" == 'command line' ]]; then
    fail "TARGET is not an input to deployment action '$action'"
fi
if [[ "${GPU_DEVICE_INPUT_ORIGIN:-}" == 'command line' ]] &&
    (( ! composes_target_runtime )); then
    fail "GPU_DEVICE is not an input to deployment action '$action'"
fi
[[ "$operator_uid" =~ ^(0|[1-9][0-9]*)$ && \
    "$operator_gid" =~ ^(0|[1-9][0-9]*)$ ]] ||
    fail 'operator identity must use numeric UID and GID values'
[[ "$localhost" == 0 || "$localhost" == 1 ]] ||
    fail 'provider localhost selection must be 0 or 1'
if [[ "$localhost" == 1 ]]; then
    [[ "$action" == config || "$action" == up ]] ||
        fail 'provider localhost selection is valid only for config or up'
elif [[ "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}" == 'command line' ]]; then
    fail 'LOCALHOST_CA_CERTIFICATE is accepted only by provider/deployment/config/localhost or provider/deployment/up/localhost'
fi

readonly repo_root="$(realpath -e -- "$(dirname -- "${BASH_SOURCE[0]}")/..")"
readonly operator_input="$repo_root/scripts/operator-input.sh"
[[ -f "$operator_input" && ! -L "$operator_input" ]] ||
    fail "expected a regular non-symlink operator input library: $operator_input"
# shellcheck source=scripts/operator-input.sh
source "$operator_input"
if [[ "$action" == init || "$action" == up ]] || \
    (( provider_check_variant )) || \
    [[ "$operator_uid" == 0 && "$uses_docker" == 1 ]]; then
    readonly secret_access="$repo_root/scripts/provider-secret-access.sh"
    [[ -f "$secret_access" && ! -L "$secret_access" ]] ||
        fail "expected a regular non-symlink secret access library: $secret_access"
    # shellcheck source=scripts/provider-secret-access.sh
    source "$secret_access"
fi
if (( uses_docker )) && [[ "$operator_uid" == 0 ]]; then
    case "$action" in
        provider-build|runner-build|config|up|status|provider-logs|runner-logs|down) ;;
        *) fail "deployment action '$action' must run as the designated non-root operator" ;;
    esac
    provider_secret_checkout_is_root_protected "$repo_root" ||
        fail 'root Docker operation requires a root-owned checkout path with no non-owner write access'
fi
deployment=''
if (( requires_deployment )); then
    deployment_inventory="$(list_initialized_deployments "$repo_root")" || exit $?
    deployment_choices=()
    [[ -z "$deployment_inventory" ]] || mapfile -t deployment_choices <<< "$deployment_inventory"
    if [[ "$action" == init ]]; then
        resolve_operator_input deployment DEPLOYMENT \
            "${DEPLOYMENT_INPUT_ORIGIN:-}" "${DEPLOYMENT_INPUT:-}" || exit $?
    else
        if [[ ( "$action" == config || "$action" == up ) && \
            "${DEPLOYMENT_INPUT_ORIGIN:-}" != 'command line' ]]; then
            ((${#deployment_choices[@]} > 0)) || fail \
                'No provider deployment is initialized.' \
                'Run: make provider/deployment/init DEPLOYMENT=<name>'
        fi
        resolve_operator_input deployment DEPLOYMENT \
            "${DEPLOYMENT_INPUT_ORIGIN:-}" "${DEPLOYMENT_INPUT:-}" \
            "${deployment_choices[@]}" || exit $?
    fi
    validate_deployment_name "$deployment" || exit $?
fi
runner=''
target=''
if (( requires_runner )); then
    resolve_runner_inputs runner target "$requires_target" || exit $?
fi
if [[ "$localhost" == 1 ]]; then
    resolve_operator_input \
        localhost_ca_input LOCALHOST_CA_CERTIFICATE \
        "${LOCALHOST_CA_CERTIFICATE_INPUT_ORIGIN:-}" \
        "${LOCALHOST_CA_CERTIFICATE_INPUT:-}" || exit $?
    [[ "$localhost_ca_input" == /* ]] ||
        fail 'LOCALHOST_CA_CERTIFICATE must be an absolute path'
fi
readonly deployment runner target localhost_ca_input
readonly models_root="$repo_root/models"
readonly model_root="$models_root/$runner"
readonly runner_root="$model_root/runner"
readonly shared_compose="$runner_root/serve.compose.yml"
readonly shared_check_compose="$runner_root/serve-check.compose.yml"
readonly runner_input_check="$runner_root/check-inputs.sh"
readonly provider_compose="$repo_root/compose/provider.yml"
readonly provider_deployment_compose="$repo_root/compose/provider-deployment.yml"
readonly provider_teardown_compose="$repo_root/compose/provider-teardown.yml"
readonly provider_localhost_compose="$repo_root/compose/provider-localhost.yml"
readonly provider_check_compose="$repo_root/compose/provider-check.yml"
# The host derives the marker basename from this container path, while Compose
# passes the same path inside the read-only fixture mount. One path therefore
# controls both fault injection and release.
readonly provider_check_interpreter_unavailability_path="/fixture/interpreter.unavailable"
readonly image_identity_resolver="$repo_root/scripts/resolve-image-identity.sh"
readonly image_build_inputs="$repo_root/scripts/image-build-inputs.sh"
readonly provider_config="$repo_root/config/deployments/$deployment/provider.toml"
readonly signing_credential="$repo_root/secrets/deployments/$deployment/provider.signing.private.json"
readonly interpreter_config="$repo_root/secrets/deployments/$deployment/openai-chat-completions.d"
readonly deployment_project_prefix=magnet-deploy-provider
readonly deployment_project="$deployment_project_prefix-$deployment"
readonly provider_stop_grace_seconds=600
readonly runner_startup_wait_seconds=45
readonly provider_startup_wait_seconds=120
# Make owns V1's single deployment platform and exports it to input identity,
# build, and Compose. Supporting more than one platform requires an explicit
# operator-facing selection fact; target-name parsing must not invent it.
image_platform=''
if (( uses_image_inputs )); then
    image_platform="${IMAGE_PLATFORM:-}"
    [[ "$image_platform" =~ ^[a-z0-9]+/[a-z0-9_]+$ ]] ||
        fail 'IMAGE_PLATFORM must be supplied by make as a canonical OS/architecture pair'
fi
readonly image_platform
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

require_repository_file() {
    local path="$1"
    [[ -f "$path" && ! -L "$path" ]] ||
        fail "expected a regular non-symlink file: $path"
    [[ "$(realpath -e -- "$path")" == "$repo_root"/* ]] ||
        fail "repository file escapes the checkout: $path"
}

if (( requires_runner )); then
    [[ -d "$models_root" && ! -L "$models_root" ]] ||
        fail "expected a non-symlink models directory: $models_root"
    [[ "$(realpath -e -- "$models_root")" == "$models_root" ]] ||
        fail 'models/ must not resolve outside the repository root'
    require_directory "$model_root"
    require_directory "$runner_root"
    if (( composes_target_runtime )); then
        require_repository_file "$shared_compose"
    fi
    if [[ "$action" == runner-check ]]; then
        require_repository_file "$shared_check_compose"
    fi
    if [[ "$action" =~ ^(runner-build|runner-check)$ ]] || \
        (( provider_check_variant )); then
        require_repository_file "$runner_input_check"
        [[ -x "$runner_input_check" ]] ||
            fail "runner input check must be executable: $runner_input_check"
    fi
    if (( provider_check_variant )); then
        require_repository_file "$provider_check_compose"
    fi
fi
if (( uses_provider_input_identity )) && [[ "$action" != provider-build ]]; then
    require_repository_file "$provider_compose"
fi
if [[ "$action" =~ ^(config|up)$ ]]; then
    require_repository_file "$provider_deployment_compose"
fi
if [[ "$action" == down ]]; then
    require_repository_file "$provider_teardown_compose"
fi
if (( uses_image_inputs )); then
    require_repository_file "$image_build_inputs"
    [[ -x "$image_build_inputs" ]] ||
        fail "image build input owner must be executable: $image_build_inputs"
fi
# Config is a preview: it renders commit-derived image references without
# requiring those images to exist or the checkout to be clean. Local image
# resolution and clean-checkout admission belong to build, check, and up.
if (( uses_image_inputs )) && [[ "$action" != config ]]; then
    require_repository_file "$image_identity_resolver"
    [[ -x "$image_identity_resolver" ]] ||
        fail "image identity resolver must be executable: $image_identity_resolver"
fi
if [[ "$localhost" == 1 ]]; then
    require_repository_file "$provider_localhost_compose"
    [[ -f "$localhost_ca_input" && ! -L "$localhost_ca_input" ]] ||
        fail "expected a regular non-symlink localhost CA certificate: $localhost_ca_input"
fi

localhost_ca_certificate=''
if [[ "$localhost" == 1 ]]; then
    localhost_ca_certificate="$(realpath -e -- "$localhost_ca_input")"
fi
readonly localhost_ca_certificate

revision=''
if (( uses_image_inputs )); then
    revision="$(git -C "$repo_root" rev-parse --verify HEAD)"
    [[ "$revision" =~ ^[0-9a-f]{40}$ ]] || fail 'Git HEAD is not one full commit id'
fi
readonly revision
if [[ -n "$revision" && "$action" != config ]]; then
    if ! initial_checkout_status="$(
        git -C "$repo_root" status --porcelain=v1 --untracked-files=all
    )"; then
        fail "Cannot start deployment action '$action' because Git could not inspect the checkout. No Docker operation was started."
    fi
    [[ -z "$initial_checkout_status" ]] || fail \
        "Cannot start deployment action '$action' because the checkout has uncommitted or untracked changes. No Docker operation was started." \
        'Inspect them with: git status --short' \
        'Finish, commit, or stash those changes, then rerun the same make target.'
fi

target_root=''
target_compose=''
runner_image_repository=''
runner_input_id=''
runner_image_ref=''
if (( requires_target )); then
    target_root="$runner_root/targets/$target"
    target_compose="$target_root/serve.compose.yml"
    runner_image_repository="magnet-deploy/runner/$runner/$target"
    if (( composes_target_runtime )); then
        runner_input_id="$(
            "$image_build_inputs" id runner "$revision" "$image_platform" \
                "$runner" "$target"
        )"
        runner_image_ref="$runner_image_repository:inputs-${runner_input_id#sha256:}"
    fi
    require_directory "$runner_root/targets"
    require_directory "$target_root"
    if (( composes_target_runtime )); then
        require_repository_file "$target_compose"
    fi
fi
readonly target_root target_compose runner_image_repository

if [[ "$action" =~ ^(config|up)$ ]]; then
    require_repository_file "$provider_config"
    require_repository_file "$signing_credential"
    [[ -d "$interpreter_config" && ! -L "$interpreter_config" ]] ||
        fail "expected a non-symlink interpreter configuration directory: $interpreter_config"
    [[ "$(realpath -e -- "$interpreter_config")" == "$repo_root"/* ]] ||
        fail "interpreter configuration escapes the repository: $interpreter_config"
fi

gpu_device=''
gpu_required=0
if [[ "${GPU_DEVICE_INPUT_ORIGIN:-}" == 'command line' ]]; then
    gpu_device=${GPU_DEVICE_INPUT:-}
fi
if (( composes_target_runtime )); then
    # Compose owns target variable requirements. Inspect its normalized model
    # instead of encoding target names or scraping implementation YAML.
    compose_variables="$(
        timeout --foreground --kill-after=2s 10s \
            docker compose --project-directory "$repo_root" \
                -f "$shared_compose" -f "$target_compose" \
                config --variables
    )" || fail 'could not inspect the selected runner target inputs'
    read -r variable_name variable_required _ <<< "$compose_variables" ||
        fail 'Docker Compose returned an empty variable inventory'
    [[ "$variable_name" == NAME && "$variable_required" == REQUIRED ]] ||
        fail 'Docker Compose returned an unrecognized variable inventory'
    while read -r variable_name variable_required _; do
        if [[ "$variable_name" == GPU_DEVICE && "$variable_required" == true ]]; then
            gpu_required=1
            break
        fi
    done <<< "$compose_variables"
fi
if [[ "${GPU_DEVICE_INPUT_ORIGIN:-}" == 'command line' && "$gpu_required" == 0 ]]; then
    fail 'GPU_DEVICE is not used by the selected runner target'
fi
if [[ "$gpu_required" == 1 && "${GPU_DEVICE_INPUT_ORIGIN:-}" != 'command line' ]]; then
    gpu_choices=()
    if command -v nvidia-smi >/dev/null 2>&1; then
        # Enumeration is only a convenience. If it is unavailable or times
        # out, the operator can still enter the required UUID explicitly.
        if gpu_inventory="$(
            timeout --foreground --kill-after=2s 10s \
                nvidia-smi --query-gpu=uuid --format=csv,noheader 2>/dev/null
        )"; then
            while IFS= read -r candidate; do
                [[ "$candidate" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] || continue
                gpu_choices+=("$candidate")
            done <<< "$gpu_inventory"
        fi
    fi
    resolve_operator_input \
        gpu_device GPU_DEVICE "${GPU_DEVICE_INPUT_ORIGIN:-}" \
        "${GPU_DEVICE_INPUT:-}" "${gpu_choices[@]}" || exit $?
fi
if [[ "${GPU_DEVICE_INPUT_ORIGIN:-}" == 'command line' || "$gpu_required" == 1 ]]; then
    [[ "$gpu_device" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]] ||
        fail 'GPU_DEVICE must be one NVIDIA GPU UUID'
    export GPU_DEVICE="$gpu_device"
fi
readonly gpu_device gpu_required

readonly provider_image_repository="magnet-deploy/provider"
provider_input_id=''
provider_image_ref=''
if (( uses_provider_input_identity )) && [[ "$action" != provider-build ]]; then
    provider_input_id="$(
        "$image_build_inputs" id provider "$revision" "$image_platform"
    )"
    provider_image_ref="$provider_image_repository:inputs-${provider_input_id#sha256:}"
fi
runner_compose_image_ref="$runner_image_ref"
provider_compose_image_ref="$provider_image_ref"
deployment_compose_snapshot=''

check_project=''
if [[ "$action" == runner-check ]] || (( provider_check_variant )); then
    # Checkout, role, runner, and target isolate checks from stable deployments.
    # Runtime and resilience share the provider role because they own the same
    # mutable topology; bounded pre-run teardown removes a stale UDS owner.
    checkout_record="$(printf '%s' "$repo_root" | sha256sum)" ||
        fail 'cannot identify this checkout for the runtime check project'
    [[ "$checkout_record" =~ ^([0-9a-f]{64})[[:space:]][[:space:]]-$ ]] ||
        fail 'sha256sum returned an invalid checkout identity'
    checkout_key=${BASH_REMATCH[1]:0:12}
    check_role=provider
    [[ "$action" != runner-check ]] || check_role=runner
    check_project="magnet-deploy-$checkout_key-$check_role-$runner-$target-check"
fi
readonly check_project

acquire_runtime_lock() {
    local runtime_directory
    if [[ "$operator_uid" == 0 ]]; then
        runtime_directory=/run/magnet-deploy
        install -d -o 0 -g 0 -m 0700 -- "$runtime_directory"
    else
        runtime_directory="/run/user/$operator_uid"
    fi
    local lock_scope
    # Runner and provider checks use distinct projects but share one runner/target
    # lock, so they cannot claim the selected target's resources concurrently.
    if (( provider_check_variant )); then
        lock_scope="check-$runner-$target"
    else
        case "$action" in
            up|down) lock_scope="provider-$deployment" ;;
            runner-check) lock_scope="check-$runner-$target" ;;
            *) fail "deployment action '$action' has no runtime lock scope" ;;
        esac
    fi
    local lock_path="$runtime_directory/magnet-deploy-$lock_scope.lock"
    [[ -d "$runtime_directory" && ! -L "$runtime_directory" ]] ||
        fail "expected the private operator runtime directory: $runtime_directory"
    [[ "$(stat -Lc '%u %a' -- "$runtime_directory")" == "$operator_uid 700" ]] ||
        fail "operator runtime directory must be same-UID mode 0700: $runtime_directory"

    # One designated deployment account owns each stable lock scope across
    # checkouts. Cross-UID arbitration is host administration, not something a
    # caller-created lock file can safely manufacture in a repository script.
    (umask 077; : >> "$lock_path")
    [[ -f "$lock_path" && ! -L "$lock_path" ]] ||
        fail "expected a regular non-symlink runtime lock: $lock_path"
    [[ "$(stat -Lc '%u %a' -- "$lock_path")" == "$operator_uid 600" ]] ||
        fail "runtime lock must be same-UID mode 0600: $lock_path"
    exec 9>>"$lock_path"
    flock -x -w 60 9 || fail "provider deployment operation is busy: $lock_scope"
}

acquire_deployment_secret_lock() {
    local secret_directory="${signing_credential%/*}"
    [[ -d "$secret_directory" && ! -L "$secret_directory" ]] ||
        fail "expected a non-symlink deployment secret directory: $secret_directory"
    deployment_secret_lock_fd=''
    provider_secret_lock_directory \
        "$secret_directory" deployment_secret_lock_fd ||
        fail "provider secret operation is busy: $deployment"
    readonly deployment_secret_lock_fd
}

if [[ "$action" == runner-check || "$action" == down ]] || \
    (( provider_check_variant )); then
    acquire_runtime_lock
fi
if [[ "$action" == up ]]; then
    acquire_runtime_lock
    acquire_deployment_secret_lock
fi

run_bounded() {
    local deadline="$1"
    shift
    timeout --foreground --kill-after=30s "$deadline" "$@"
}

compose_deployment() {
    local deadline="$1"
    shift
    export RUNNER_IMAGE_REF="$runner_compose_image_ref"
    export PROVIDER_IMAGE_REF="$provider_compose_image_ref"
    export PROVIDER_CONFIG_PATH="$provider_config"
    export PROVIDER_SIGNING_CREDENTIAL_PATH="$signing_credential"
    export INTERPRETER_CONFIG_PATH="$interpreter_config"
    export PROVIDER_DEPLOYMENT="$deployment"
    local -a compose_files=()
    if [[ -n "$deployment_compose_snapshot" ]]; then
        compose_files=(-f "$deployment_compose_snapshot")
    else
        compose_files=(
            -f "$shared_compose"
            -f "$target_compose"
            -f "$provider_compose"
            -f "$provider_deployment_compose"
        )
        if [[ "$localhost" == 1 ]]; then
            export LOCALHOST_CA_CERTIFICATE_PATH="$localhost_ca_certificate"
            compose_files+=(-f "$provider_localhost_compose")
        fi
    fi
    run_bounded "$deadline" \
        docker compose -p "$deployment_project" \
        --project-directory "$repo_root" \
        "${compose_files[@]}" "$@"
}

compose_teardown() {
    local deadline=$1
    shift
    # Teardown is addressed by deployment, not by whichever runner definition
    # happened to create it. The target-independent graph preserves stop order;
    # omitting --volumes retains terminal-delivery state for reconciliation.
    run_bounded "$deadline" docker compose -p "$deployment_project" \
        --project-directory "$repo_root" -f "$provider_teardown_compose" \
        "$@"
}

compose_runner_check() {
    local deadline="$1"
    shift
    export RUNNER_IMAGE_REF="$runner_compose_image_ref"
    run_bounded "$deadline" \
        docker compose -p "$check_project" \
        --project-directory "$repo_root" \
        -f "$shared_compose" -f "$target_compose" \
        -f "$shared_check_compose" "$@"
}

compose_provider_check() {
    local deadline="$1"
    shift
    export RUNNER_IMAGE_REF="$runner_compose_image_ref"
    export PROVIDER_IMAGE_REF="$provider_compose_image_ref"
    export PROVIDER_CHECK_INTERPRETER_UNAVAILABILITY_MARKER="$provider_check_interpreter_unavailability_path"
    run_bounded "$deadline" \
        docker compose -p "$check_project" \
        --project-directory "$repo_root" \
        -f "$shared_compose" -f "$target_compose" \
        -f "$provider_compose" -f "$provider_check_compose" "$@"
}

deployment_status() {
    local container_snapshot
    if ! container_snapshot="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=$deployment_project" \
            --format 'service={{.Label "com.docker.compose.service"}}\toneoff={{.Label "com.docker.compose.oneoff"}}\tdeployment={{.Label "io.magnet.deployment"}}\tid={{.ID}}\timage={{.Image}}\tinputs={{.Label "io.magnet.image.input-id"}}\trevision={{.Label "org.opencontainers.image.revision"}}\ttarget={{.Label "io.magnet.runner.target"}}\tstate={{.State}}\tstatus={{.Status}}\tcheckout={{.Label "com.docker.compose.project.working_dir"}}'
    )"; then
        fail "Cannot complete provider status: Docker could not inspect deployment project $deployment_project."
    fi
    local running_provider_id=''
    local provider_count=0 runner_count=0 oneoff_count=0
    local row service_field oneoff_field deployment_field id_field image_field inputs_field revision_field target_field
    local state_field status_field checkout_field extra
    if [[ -n "$container_snapshot" ]]; then
        while IFS= read -r row; do
            IFS=$'\t' read -r service_field oneoff_field deployment_field id_field image_field inputs_field revision_field \
                target_field state_field status_field checkout_field extra <<< "$row"
            [[ "$service_field" == service=?* && \
                ( "$oneoff_field" == oneoff=True || "$oneoff_field" == oneoff=False ) && \
                "$deployment_field" == "deployment=$deployment" && \
                "$id_field" =~ ^id=[0-9a-f]{64}$ && \
                "$image_field" == image=* && \
                "$inputs_field" == inputs=* && \
                "$revision_field" == revision=* && \
                "$target_field" == target=* && \
                "$state_field" == state=* && \
                "$status_field" == status=* && \
                "$checkout_field" == "checkout=$repo_root" && -z "${extra:-}" ]] ||
                fail "Cannot complete provider status: Docker returned an unrecognized container record for $deployment_project."
            for field in "$service_field" "$oneoff_field" "$deployment_field" "$image_field" "$inputs_field" "$revision_field" \
                "$target_field" "$state_field" "$status_field" "$checkout_field"; do
                [[ "$field" != *[[:cntrl:]]* ]] ||
                    fail "Cannot complete provider status: Docker returned an unsafe container record for $deployment_project."
            done
            [[ "$service_field" == service=provider || "$service_field" == service=runner ]] ||
                fail "Cannot complete provider status: project $deployment_project contains an unknown service."
            if [[ "$oneoff_field" == oneoff=True ]]; then
                ((oneoff_count += 1))
                continue
            fi
            case "$service_field" in
                service=provider)
                    ((provider_count += 1))
                    (( provider_count <= 1 )) ||
                        fail "Cannot complete provider status: project $deployment_project has multiple provider containers."
                    [[ "$state_field" != state=running ]] ||
                        running_provider_id="${id_field#id=}"
                    ;;
                service=runner)
                    ((runner_count += 1))
                    (( runner_count <= 1 )) ||
                        fail "Cannot complete provider status: project $deployment_project has multiple runner containers."
                    ;;
            esac
        done <<< "$container_snapshot"
    fi
    [[ -z "$container_snapshot" ]] || printf '%s\n' "$container_snapshot"
    (( oneoff_count == 0 )) || printf \
        'provider lifecycle note: %d Compose one-off container record(s) shown above; excluded from durable service state\n' \
        "$oneoff_count"

    local volume_snapshot volume_row volume_name volume_deployment volume_extra
    volume_snapshot="$(
        run_bounded 60s docker volume ls \
            --filter "label=com.docker.compose.project=$deployment_project" \
            --format '{{.Name}}\t{{.Label "io.magnet.deployment"}}'
    )" || fail "Cannot complete provider status: Docker could not inspect retained volumes for $deployment_project."
    while IFS= read -r volume_row; do
        [[ -n "$volume_row" ]] || continue
        IFS=$'\t' read -r volume_name volume_deployment volume_extra <<< "$volume_row"
        [[ "$volume_name" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ && \
            "$volume_deployment" == "$deployment" && -z "${volume_extra:-}" ]] ||
            fail "Cannot complete provider status: Docker returned an unrecognized volume record for $deployment_project."
        printf 'volume=%s\tdeployment=%s\n' "$volume_name" "$volume_deployment"
    done <<< "$volume_snapshot"

    if [[ -z "$running_provider_id" ]]; then
        printf '%s\n' 'provider lifecycle record unavailable: no running durable provider container'
    else
        if ! run_bounded 30s docker exec "$running_provider_id" \
            python -P -m magnet_provider.provider_process status; then
            printf '%s\n' \
                'provider lifecycle record unavailable: the provider was running in the captured Docker snapshot, but its record could not be read'
        fi
    fi
}

suggest_log_targets() {
    local service=$1
    local snapshot
    if ! snapshot="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.service=$service" \
            --filter "label=com.docker.compose.oneoff=False" \
            --format '{{.ID}}\t{{.State}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}'
    )"; then
        printf '%s\n' \
            "Potential $service containers unavailable: Docker inspection failed." >&2
        return
    fi

    local -a candidates=()
    local row container_id state project working_directory candidate_deployment
    local expected_project extra
    while IFS= read -r row; do
        [[ -n "$row" ]] || continue
        IFS=$'\t' read -r container_id state project working_directory \
            candidate_deployment extra <<< "$row"
        [[ "$container_id" =~ ^[0-9a-f]{64}$ && \
            "$state" =~ ^[a-z]+$ && \
            "$project" =~ ^[a-z0-9][a-z0-9_.-]*$ && \
            "$candidate_deployment" =~ ^[a-z0-9][a-z0-9_-]*$ && \
            -z "${extra:-}" ]] || continue
        expected_project="$deployment_project_prefix-$candidate_deployment"
        [[ "$project" == "$expected_project" && \
            "$working_directory" == "$repo_root" ]] || continue
        candidates+=("$candidate_deployment"$'\t'"$state"$'\t'"$container_id")
    done <<< "$snapshot"

    if (( ${#candidates[@]} == 0 )); then
        printf '%s\n' \
            "Potential $service containers: none found for this checkout." >&2
        return
    fi

    printf 'Potential %s containers:\n' "$service" >&2
    while IFS=$'\t' read -r candidate_deployment state container_id; do
        printf '  DEPLOYMENT=%s state=%s container=%s\n' \
            "$candidate_deployment" "$state" "${container_id:0:12}" >&2
        printf '    make %s/logs DEPLOYMENT=%s\n' \
            "$service" "$candidate_deployment" >&2
        printf '    docker logs --follow --timestamps --tail 200 %s\n' \
            "$container_id" >&2
    done < <(printf '%s\n' "${candidates[@]}" | sort -u)
}

deployment_logs() {
    local service=$1
    local observed
    if ! observed="$(
        run_bounded 60s docker ps -a --no-trunc \
            --filter "label=com.docker.compose.project=$deployment_project" \
            --filter "label=com.docker.compose.service=$service" \
            --filter "label=io.magnet.deployment=$deployment" \
            --filter "label=com.docker.compose.oneoff=False" \
            --format '{{.ID}}\t{{.Label "com.docker.compose.project.working_dir"}}'
    )"; then
        fail "Cannot show $service logs: Docker could not inspect deployment project $deployment_project."
    fi

    local -a container_records=()
    mapfile -t container_records < <(printf '%s' "$observed")
    if (( ${#container_records[@]} != 1 )); then
        if (( ${#container_records[@]} == 0 )); then
            printf 'Cannot show %s logs: project %s has no %s container.\n' \
                "$service" "$deployment_project" "$service" >&2
        else
            printf 'Cannot show %s logs: project %s does not identify exactly one %s container.\n' \
                "$service" "$deployment_project" "$service" >&2
        fi
        suggest_log_targets "$service"
        return 2
    fi
    local container_id working_directory extra
    IFS=$'\t' read -r container_id working_directory extra <<< "${container_records[0]}"
    [[ "$container_id" =~ ^[0-9a-f]{64}$ && \
        "$working_directory" == "$repo_root" && -z "${extra:-}" ]] ||
        fail "Cannot show $service logs: the selected container does not belong to this checkout."

    printf 'Following %s logs: DEPLOYMENT=%s container=%s\n' \
        "$service" "$deployment" "${container_id:0:12}" >&2
    if [[ "$service" == provider ]]; then
        printf '%s\n' \
            'Provider INFO logging is event-driven; healthy idle polling is intentionally silent.' \
            'No following lines means this container has no retained or new provider events.' >&2
    fi
    printf '%s\n' 'Press Ctrl-C to stop following.' >&2

    # Following one captured container is intentional: replacement ends this
    # stream rather than silently switching the operator to a different process.
    exec docker logs --follow --timestamps --tail 200 "$container_id"
}

require_owned_deployment_project() {
    local posture=$1
    [[ "$posture" == up-safe || "$posture" == teardown-owned ]] ||
        fail 'deployment project inspection requires an up-safe or teardown-owned posture'
    local observed
    observed="$(
        run_bounded 60s docker ps -a \
            --filter "label=com.docker.compose.project=$deployment_project" \
            --format '{{.Label "com.docker.compose.service"}}\t{{.Label "com.docker.compose.project.working_dir"}}\t{{.Label "io.magnet.deployment"}}\t{{.Label "com.docker.compose.oneoff"}}'
    )" || fail "could not inspect deployment project: $deployment_project"

    local -a entries=()
    mapfile -t entries < <(printf '%s' "$observed")
    local runner_count=0
    local provider_count=0
    local ownership_problem=''
    local ownership_recovery="Retire only the named deployment with: make provider/deployment/down DEPLOYMENT=$deployment"
    local entry service working_directory observed_deployment oneoff extra
    for entry in "${entries[@]}"; do
        IFS=$'\t' read -r service working_directory observed_deployment oneoff extra <<< "$entry"
        [[ -n "$service" && -n "$working_directory" && -z "${extra:-}" ]] ||
            fail "deployment project contains an invalid service record: $deployment_project"
        [[ "$working_directory" == "$repo_root" ]] ||
            fail "Cannot operate on $deployment_project: its $service container belongs to another checkout."
        [[ "$observed_deployment" == "$deployment" ]] || fail \
            "Cannot operate on $deployment_project: its $service container is not owned by named deployment $deployment." \
            'A foreign project may retain an undelivered terminal result; reconcile and retire it with the revision that created it before retrying.'
        [[ "$posture" == up-safe ]] || continue
        [[ "$oneoff" == False ]] ||
            ownership_problem="Cannot replace $deployment_project while it contains a one-off container."
        case "$service" in
            runner)
                ((runner_count += 1))
                (( runner_count <= 1 )) || ownership_problem="deployment project contains multiple runner containers: $deployment_project"
                ;;
            provider)
                ((provider_count += 1))
                (( provider_count <= 1 )) || ownership_problem="deployment project contains multiple provider containers: $deployment_project"
                ;;
            *) ownership_problem="Cannot operate on $deployment_project: it contains a container outside the current provider and runner services." ;;
        esac
    done
    if [[ -n "$ownership_problem" ]]; then
        fail "$ownership_problem" "$ownership_recovery"
    fi
}

require_owned_deployment_volumes() {
    local logical expected snapshot row volume project volume_label observed_deployment extra
    for logical in provider-state runner-session; do
        expected="${deployment_project}_${logical}"
        snapshot="$(
            run_bounded 60s docker volume ls \
                --filter "name=^${expected}$" \
                --format '{{.Name}}\t{{.Label "com.docker.compose.project"}}\t{{.Label "com.docker.compose.volume"}}\t{{.Label "io.magnet.deployment"}}'
        )" || fail "could not inspect retained volume $expected"
        [[ -n "$snapshot" ]] || continue
        IFS=$'\t' read -r volume project volume_label observed_deployment extra <<< "$snapshot"
        [[ "$volume" == "$expected" && "$project" == "$deployment_project" && \
            "$volume_label" == "$logical" && "$observed_deployment" == "$deployment" && \
            -z "${extra:-}" && "$snapshot" != *$'\n'* ]] || fail \
            "Cannot use retained volume $expected: its Docker ownership labels do not identify named deployment $deployment." \
            'Reconcile and retire the deployment that created this durable state before retrying.'
    done
}

require_running_service_image() {
    local service=$1
    local expected_image_id=$2
    local effect_state=$3
    local container_id observed_image_id reason

    if ! container_id="$(compose_deployment 60s ps -q "$service")"; then
        reason="Compose could not inspect the running $service service."
    elif [[ ! "$container_id" =~ ^[0-9a-f]{12,64}$ ]]; then
        reason="Compose did not report exactly one running $service container."
    elif ! observed_image_id="$(
        run_bounded 60s docker inspect --format '{{.Image}}' "$container_id"
    )"; then
        reason="Docker could not inspect the running $service container."
    elif [[ ! "$observed_image_id" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        reason="Docker returned a malformed image identity for the running $service container."
    elif [[ "$observed_image_id" != "$expected_image_id" ]]; then
        reason="$service is running $observed_image_id, but this operation selected $expected_image_id."
    else
        return 0
    fi
    fail \
        "Cannot verify provider replacement: $reason" \
        "$effect_state" \
        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
}

# Return 0 only for the captured clean commit, 1 for observed drift, and 2 when
# Git cannot establish either fact. Callers distinguish correctable drift from
# an inspection failure whose checkout state is unknown.
checkout_matches_captured_revision() {
    local observed_status observed_revision
    observed_status="$(
        git -C "$repo_root" status --porcelain=v1 --untracked-files=all
    )" || return 2
    observed_revision="$(
        git -C "$repo_root" rev-parse --verify HEAD
    )" || return 2
    [[ -z "$observed_status" && "$observed_revision" == "$revision" ]]
}

require_build_checkout() {
    require_checkout_matches_capture \
        'Cannot start the image build: the checkout changed after its inputs were selected.' \
        'Rerun the build from the current clean checkout.' \
        'Cannot start the image build: Git could not inspect the checkout.'
}

require_checkout_matches_capture() {
    local changed_message=$1 recovery=$2 inspect_message=$3 result
    if checkout_matches_captured_revision; then
        return
    else
        result=$?
    fi
    (( result != 2 )) ||
        fail "$inspect_message"
    fail "$changed_message" "$recovery"
}

require_selected_checkout() {
    require_checkout_matches_capture \
        'Cannot continue with the selected images: the checkout changed after their inputs were identified.' \
        'No production container was changed. Wait for Git activity to finish, make the checkout clean, and rerun the original make command.' \
        'Cannot continue with the selected images: Git could not inspect the checkout.'
}

require_captured_checkout() {
    require_checkout_matches_capture \
        'Cannot confirm the completed image build: the checkout changed after its inputs were captured.' \
        'The inputs-tagged image may exist locally; rerun the build from the current clean checkout.' \
        'Cannot confirm the completed image build: Git could not inspect the checkout; the inputs-tagged image may exist locally.'
}

require_built_image_identity() {
    local role=$1 reference=$2 input_id=$3
    local -a selection=("$role" "$reference" "$input_id")
    [[ "$role" != runner ]] || selection+=("$target")
    if ! "$image_identity_resolver" "${selection[@]}" >/dev/null; then
        fail \
            "Cannot complete $role image build: the build completed, so local tag $reference may have changed, but its exact image identity and recorded build provenance could not be confirmed."
    fi
}

select_exact_stack_images() {
    local provider_selection_failed=0
    local runner_selection_failed=0

    if ! provider_compose_image_ref="$(
        "$image_identity_resolver" provider "$provider_image_ref" "$provider_input_id"
    )"; then
        provider_selection_failed=1
    fi
    if ! runner_compose_image_ref="$(
        "$image_identity_resolver" runner "$runner_image_ref" "$runner_input_id" "$target"
    )"; then
        runner_selection_failed=1
    fi
    if (( provider_selection_failed || runner_selection_failed )); then
        printf '%s\n' \
            'Create or repair the required local image(s) with:' >&2
        if (( provider_selection_failed )); then
            printf '  %s\n' 'make provider/image/build' >&2
        fi
        if (( runner_selection_failed )); then
            printf '  make runner/image/build RUNNER=%s TARGET=%s\n' \
                "$runner" "$target" >&2
        fi
        fail \
            'No runtime container was changed.' \
            'After the build command(s) succeed, repeat the original operation.'
    fi
}

initialize_deployment() {
    local config_parent="$repo_root/config/deployments"
    local secret_parent="$repo_root/secrets/deployments"
    local config_directory="$config_parent/$deployment"
    local secret_directory="$secret_parent/$deployment"
    local interpreter_directory="$secret_directory/openai-chat-completions.d"
    local config_template="$repo_root/config/provider.toml.example"
    local interpreter_template="$repo_root/secrets/openai-chat-completions.d/10-remote.toml.example"

    require_repository_file "$config_template"
    require_repository_file "$interpreter_template"
    if [[ "$operator_uid" == 0 ]] &&
        ! provider_secret_checkout_is_root_protected "$repo_root"; then
        fail 'root initialization requires a root-owned checkout path with no non-owner write access'
    fi
    for parent in "$repo_root/config" "$repo_root/secrets"; do
        [[ -d "$parent" && ! -L "$parent" ]] ||
            fail "expected a non-symlink deployment parent: $parent"
    done
    for parent in "$config_parent" "$secret_parent"; do
        if [[ -e "$parent" || -L "$parent" ]]; then
            [[ -d "$parent" && ! -L "$parent" ]] ||
                fail "deployment parent is not a regular directory: $parent"
        else
            mkdir --mode=0700 -- "$parent"
        fi
    done
    if [[ -e "$config_directory" || -L "$config_directory" ]]; then
        [[ -d "$config_directory" && ! -L "$config_directory" ]] ||
            fail "deployment config path is not a regular directory: $config_directory"
    else
        mkdir --mode=0755 -- "$config_directory"
    fi
    for directory in "$secret_directory" "$interpreter_directory"; do
        if [[ -e "$directory" || -L "$directory" ]]; then
            [[ -d "$directory" && ! -L "$directory" ]] ||
                fail "deployment secret path is not a regular directory: $directory"
        else
            mkdir --mode=0700 -- "$directory"
        fi
    done
    if [[ "$operator_uid" != 0 ]]; then
        for directory in "$config_parent" "$secret_parent" \
            "$config_directory" "$secret_directory" "$interpreter_directory"; do
            [[ "$(stat -Lc '%u' -- "$directory")" == "$operator_uid" ]] ||
                fail "operator does not own initialized deployment directory: $directory"
        done
    fi
    install_initialized_file "$config_template" "$provider_config" 0644 \
        'deployment config' preserve
    local endpoint_example="$interpreter_directory/10-remote.toml.example"
    install_initialized_file "$interpreter_template" "$endpoint_example" 0600 \
        'deployment endpoint example' refresh
    printf '%s\n' \
        "Deployment initialized: $deployment" \
        "  Edit: config/deployments/$deployment/provider.toml" \
        "  Add interpreter endpoint: secrets/deployments/$deployment/openai-chat-completions.d/*.toml" \
        "  Install API credential: make provider/credential/install DEPLOYMENT=$deployment" \
        "  Prepare access: make provider/secrets/prepare DEPLOYMENT=$deployment"
}

install_initialized_file() {
    local source=$1 destination=$2 mode=$3 description=$4 policy=$5
    [[ "$policy" == preserve || "$policy" == refresh ]] ||
        fail "unknown initialized-file policy: $policy"
    if [[ -e "$destination" || -L "$destination" ]]; then
        [[ -f "$destination" && ! -L "$destination" ]] ||
            fail "$description is not a regular file: $destination"
        [[ "$policy" == refresh ]] || return 0
        # The example is a projection of the reviewed template. Preserve its
        # inode when already current; refresh only actual template changes.
        cmp -s -- "$source" "$destination" && return
    fi

    local directory="${destination%/*}" stage
    stage="$(mktemp "$directory/.${destination##*/}.tmp.XXXXXX")"
    if ! install -m "$mode" -- "$source" "$stage"; then
        rm -f -- "$stage"
        fail "Cannot stage $description: $destination"
    fi
    if [[ "$policy" == refresh ]]; then
        if ! mv -fT -- "$stage" "$destination"; then
            rm -f -- "$stage"
            fail "Cannot refresh $description: $destination"
        fi
        return
    fi
    # A hard-link publication cannot overwrite a concurrent winner and makes
    # the complete staged inode visible in one filesystem operation.
    if ! ln -- "$stage" "$destination" 2>/dev/null; then
        rm -f -- "$stage"
        [[ -f "$destination" && ! -L "$destination" ]] ||
            fail "Cannot publish $description as a regular file: $destination"
        return
    fi
    rm -f -- "$stage"
}

list_deployments() {
    local inventory name
    inventory="$(list_initialized_deployments "$repo_root")" || exit $?
    if [[ -z "$inventory" ]]; then
        printf '%s\n' 'No initialized provider deployments.'
        return
    fi
    while IFS= read -r name; do
        printf 'DEPLOYMENT=%s\n' "$name"
    done <<< "$inventory"
}

case "$action" in
    init) initialize_deployment ;;
    list) list_deployments ;;
    provider-build)
        require_build_checkout
        build_context="$(mktemp -d)"
        trap 'rm -rf "$build_context"' EXIT
        # The same owner returns the ID while materializing its exact Git blobs;
        # no worktree file or Docker ignore policy can widen this build.
        provider_input_id="$(
            "$image_build_inputs" materialize provider "$revision" \
                "$image_platform" "$build_context"
        )"
        provider_image_ref="$provider_image_repository:inputs-${provider_input_id#sha256:}"
        build_status=0
        run_bounded 10m docker build --pull \
            --platform "$image_platform" \
            --build-arg "SOURCE_REVISION=$revision" \
            --build-arg "IMAGE_INPUT_ID=$provider_input_id" \
            --file "$build_context/containers/provider/Dockerfile" \
            --tag "$provider_image_ref" \
            "$build_context" || build_status=$?
        if (( build_status != 0 )); then
            printf '%s\n' \
                "Cannot complete provider image build: the bounded Docker build did not finish successfully for $provider_image_ref (outer deadline: 10 minutes)." \
                'The inputs-tagged image may exist locally, but its final identity was not verified.' \
                'Rerun: make provider/image/build' >&2
            exit "$build_status"
        fi
        rm -rf "$build_context"
        trap - EXIT
        require_captured_checkout
        require_built_image_identity provider "$provider_image_ref" "$provider_input_id"
        printf 'built %s\n' "$provider_image_ref"
        ;;
    runner-build)
        require_build_checkout
        "$runner_input_check" --target "$target"
        # The runner proof may inspect a large model closure. Recheck before
        # capture so a concurrent clean commit cannot trigger a stale build.
        require_build_checkout
        build_context="$(mktemp -d)"
        trap 'rm -rf "$build_context"' EXIT
        runner_input_id="$(
            "$image_build_inputs" materialize runner "$revision" \
                "$image_platform" "$runner" "$target" "$build_context"
        )"
        runner_image_ref="$runner_image_repository:inputs-${runner_input_id#sha256:}"
        build_status=0
        run_bounded 6h docker build --pull \
            --platform "$image_platform" \
            --build-arg "RUNNER_TARGET=$target" \
            --build-arg "SOURCE_REVISION=$revision" \
            --build-arg "IMAGE_INPUT_ID=$runner_input_id" \
            --file "$build_context/models/$runner/runner/Dockerfile.runner" \
            --tag "$runner_image_ref" \
            "$build_context" || build_status=$?
        if (( build_status != 0 )); then
            printf '%s\n' \
                "Cannot complete runner image build: the bounded Docker build did not finish successfully for $runner_image_ref (outer deadline: 6 hours)." \
                'The inputs-tagged image may exist locally, but its final identity was not verified.' \
                "Rerun: make runner/image/build RUNNER=$runner TARGET=$target" >&2
            exit "$build_status"
        fi
        rm -rf "$build_context"
        trap - EXIT
        require_captured_checkout
        require_built_image_identity runner "$runner_image_ref" "$runner_input_id"
        printf 'built %s\n' "$runner_image_ref"
        ;;
    runner-check)
        require_selected_checkout
        # Model/source/artifact authority belongs to the selected runner. The
        # generic runtime only requires and invokes that local proof boundary.
        "$runner_input_check" --target "$target"
        runner_compose_image_ref="$(
            "$image_identity_resolver" runner "$runner_image_ref" "$runner_input_id" "$target"
        )"
        require_selected_checkout
        check_assertions_passed=0
        cleanup_failed_check() {
            local status=$?
            trap - EXIT
            set +e
            if is_cancellation_status "$status"; then
                printf 'Warning: runner check cancellation returned immediately; Compose project %s may remain.\n' \
                    "$check_project" >&2
                exit "$status"
            fi
            if (( status != 0 && ! check_assertions_passed )); then
                # This fixture-only lane may retain bounded runner output before
                # teardown; it preserves otherwise-detached execution evidence.
                local runner_evidence_cancellation="Runner check evidence collection was interrupted; Compose project $check_project may remain."
                compose_runner_check 60s ps -a >&2 ||
                    preserve_diagnostic_cancellation "$?" \
                        "$runner_evidence_cancellation"
                compose_runner_check 60s logs --no-color --tail 80 runner >&2 ||
                    preserve_diagnostic_cancellation "$?" \
                        "$runner_evidence_cancellation"
            fi
            local check_cleanup_status=0
            compose_runner_check 2m down --volumes --remove-orphans \
                >/dev/null 2>&1 || check_cleanup_status=$?
            if is_cancellation_status "$check_cleanup_status"; then
                printf 'Warning: runner check cleanup was interrupted; Compose project %s may remain.\n' \
                    "$check_project" >&2
                exit "$check_cleanup_status"
            elif (( check_cleanup_status != 0 )); then
                printf 'Warning: could not remove runner check project %s; check containers or volumes may remain.\n' \
                    "$check_project" >&2
            elif (( status != 0 && check_assertions_passed )); then
                printf 'Cleanup retry removed runner check project %s.\n' \
                    "$check_project" >&2
            fi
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
        if ! runner_exit_status="$(run_bounded 30s docker wait "$runner_container")"; then
            fail \
                'Cannot complete runner check: the provider probe completed, but the runner terminal status was not observed within 30 seconds.' \
                'Cleanup will be attempted.'
        fi
        [[ "$runner_exit_status" == 72 ]] ||
            fail "runner did not classify provider owner loss: status $runner_exit_status"
        check_assertions_passed=1
        compose_runner_check 2m down --volumes --remove-orphans ||
            exit_external_failure "$?" \
                'Cannot complete runner check: runtime assertions passed, but removing the disposable check project did not complete successfully.' \
                'If removal was not interrupted, cleanup will be attempted once more.'
        trap - EXIT
        printf 'checked %s\n' "$runner_image_ref"
        ;;
    check|resilience-check)
        require_selected_checkout
        "$runner_input_check" --target "$target"
        select_exact_stack_images

        fixture_directory="$(mktemp -d)"
        interpreter_unavailability_marker=''
        provider_check_configured=0
        check_assertions_passed=0
        # Preserve the triggering status, read bounded evidence only after the
        # failed run terminates, and retain fixture files if Docker cannot remove
        # the project that mounts them.
        cleanup_provider_check() {
            local status=$?
            trap - EXIT
            set +e
            if is_cancellation_status "$status"; then
                printf 'Warning: provider check cancellation returned immediately; Compose project %s or fixture directory %s may remain.\n' \
                    "$check_project" "$fixture_directory" >&2
                exit "$status"
            fi
            local project_removed=0
            if (( provider_check_configured )); then
                if (( status != 0 && ! check_assertions_passed )); then
                    # Terminate every disposable participant before reading failure
                    # evidence. A failed assertion after fault release must not
                    # leave the provider mutating the fake API while logs stream.
                    local kill_status=0
                    compose_provider_check 60s kill >/dev/null 2>&1 ||
                        kill_status=$?
                    if is_cancellation_status "$kill_status"; then
                        exit_external_failure "$kill_status" \
                            "Provider check participant termination was interrupted; Compose project $check_project and fixture directory $fixture_directory may remain."
                    elif (( kill_status == 0 )); then
                        # Only the fixture and provider are governed by this
                        # lane's content-free logging contract. Copied model code
                        # is deliberately excluded from retained evidence.
                        local provider_check_evidence_cancellation="Provider check evidence collection was interrupted; Compose project $check_project and fixture directory $fixture_directory may remain."
                        compose_provider_check 60s ps -a >&2 ||
                            preserve_diagnostic_cancellation "$?" \
                                "$provider_check_evidence_cancellation"
                        compose_provider_check 60s logs --no-color --tail 80 \
                            fixture provider >&2 ||
                            preserve_diagnostic_cancellation "$?" \
                                "$provider_check_evidence_cancellation"
                    else
                        printf 'Warning: could not stop provider check project %s; skipped mutable failure logs.\n' \
                            "$check_project" >&2
                    fi
                fi
                local -a down_arguments=(down --volumes --remove-orphans)
                if (( status != 0 && ! check_assertions_passed )); then
                    # Failed cleanup stays non-graceful even if preliminary
                    # termination missed a participant, so that participant gets
                    # no shutdown window in which to mutate the fixture.
                    down_arguments=(down --timeout 0 --volumes --remove-orphans)
                fi
                local check_cleanup_status=0
                compose_provider_check 11m "${down_arguments[@]}" \
                    >/dev/null 2>&1 || check_cleanup_status=$?
                if is_cancellation_status "$check_cleanup_status"; then
                    printf 'Warning: provider check cleanup was interrupted; Compose project %s and fixture directory %s may remain.\n' \
                        "$check_project" "$fixture_directory" >&2
                    exit "$check_cleanup_status"
                elif (( check_cleanup_status == 0 )); then
                    project_removed=1
                    if (( status != 0 && check_assertions_passed )); then
                        printf 'Cleanup retry removed provider check project %s.\n' \
                            "$check_project" >&2
                    fi
                else
                    printf 'Warning: could not remove provider check project %s; check containers or volumes may remain.\n' \
                        "$check_project" >&2
                fi
            fi
            if (( ! provider_check_configured || project_removed )); then
                local fixture_cleanup_status=0
                rm -rf -- "$fixture_directory" || fixture_cleanup_status=$?
                if is_cancellation_status "$fixture_cleanup_status"; then
                    printf 'Warning: provider-check fixture cleanup was interrupted; directory %s may remain.\n' \
                        "$fixture_directory" >&2
                    exit "$fixture_cleanup_status"
                elif (( fixture_cleanup_status != 0 )); then
                    printf 'Warning: could not remove provider-check fixture directory %s; it may still contain check-only credentials.\n' \
                        "$fixture_directory" >&2
                fi
            else
                printf 'Warning: preserved provider-check fixture directory %s because its Docker project remains.\n' \
                    "$fixture_directory" >&2
            fi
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
        provider_fixture_directory="$fixture_directory/provider"
        peer_fixture_directory="$fixture_directory/peer"
        if [[ "$action" == resilience-check ]]; then
            interpreter_unavailability_marker="$peer_fixture_directory/${provider_check_interpreter_unavailability_path##*/}"
            install -m 0600 /dev/null "$interpreter_unavailability_marker"
            [[ -f "$interpreter_unavailability_marker" && \
                ! -L "$interpreter_unavailability_marker" ]] ||
                fail 'could not create the fixture interpreter outage marker'
        fi
        fixture_directories=(
            "$provider_fixture_directory"
            "$provider_fixture_directory/openai-chat-completions.d"
            "$peer_fixture_directory"
        )
        fixture_files=(
            "$provider_fixture_directory/provider.toml"
            "$provider_fixture_directory/provider.signing.private.json"
            "$provider_fixture_directory/server-a-ca.crt"
            "$provider_fixture_directory/openai-chat-completions.d/10-fixture.toml"
            "$peer_fixture_directory/server.crt"
            "$peer_fixture_directory/server.key"
        )
        if [[ -n "$interpreter_unavailability_marker" ]]; then
            fixture_files+=("$interpreter_unavailability_marker")
        fi
        setfacl --remove-default -- "$fixture_directory"
        setfacl --remove-all -- \
            "$fixture_directory" \
            "${fixture_directories[@]}" \
            "${fixture_files[@]}"
        setfacl -m "u::rwx,u:$provider_secret_uid:--x,g::---,m::--x,o::---" \
            "$fixture_directory"
        setfacl -m "$provider_secret_directory_acl" \
            "${fixture_directories[@]}"
        setfacl -m "$provider_secret_file_acl" \
            "${fixture_files[@]}"

        export PROVIDER_CONFIG_PATH="$provider_fixture_directory/provider.toml"
        export PROVIDER_SIGNING_CREDENTIAL_PATH="$provider_fixture_directory/provider.signing.private.json"
        export INTERPRETER_CONFIG_PATH="$provider_fixture_directory/openai-chat-completions.d"
        export PROVIDER_CHECK_SERVER_A_CA_CERTIFICATE="$provider_fixture_directory/server-a-ca.crt"
        export PROVIDER_CHECK_PEER_DIRECTORY="$peer_fixture_directory"
        require_selected_checkout
        provider_check_configured=1

        # A stale project could retain containers or the private UDS volume;
        # successful removal is a precondition for observing this run alone.
        compose_provider_check 11m down --volumes --remove-orphans
        compose_provider_check 2m up -d --no-build --pull never
        # Lifecycle and terminal assertions belong to the containers created by
        # this run. Capture their IDs once and retain that exact container set.
        fixture_container="$(compose_provider_check 60s ps -q fixture)"
        provider_container="$(compose_provider_check 60s ps -q provider)"
        runner_container="$(compose_provider_check 60s ps -q runner)"
        for observed in "$fixture_container" "$provider_container" "$runner_container"; do
            [[ -n "$observed" && "$observed" != *$'\n'* ]] ||
                fail 'provider check did not create exactly one container per service'
        done

        # Hold the outage until the pinned provider publishes degradation. The
        # fixture rejects a second start, so completion after release proves
        # recovery inside the original Attempt.
        if [[ "$action" == resilience-check ]]; then
            observed_status=''
            status_deadline=$((SECONDS + provider_startup_wait_seconds))
            while (( SECONDS < status_deadline )); do
                if observed_status="$(
                    run_bounded 5s docker exec "$provider_container" \
                        python -P -m magnet_provider.provider_process status \
                        2>/dev/null
                )" && [[ "$observed_status" == unready:analysis ]]; then
                    break
                fi
                if ! participant_states="$(
                    run_bounded 5s docker inspect --format '{{.State.Running}}' \
                        "$fixture_container" "$provider_container" "$runner_container" \
                        2>/dev/null
                )"; then
                    fail 'Cannot complete provider resilience check: Docker could not inspect the exact fixture, provider, and runner containers.'
                fi
                if [[ "$participant_states" != $'true\ntrue\ntrue' ]]; then
                    participant_states=${participant_states//$'\n'/, }
                    fail \
                        'Cannot complete provider resilience check: a scenario container stopped before the provider published unready:analysis.' \
                        "Running states (fixture, provider, runner): $participant_states"
                fi
                sleep 1
            done
            [[ "$observed_status" == unready:analysis ]] || fail \
                "Cannot complete provider resilience check: no poll begun during the $provider_startup_wait_seconds-second observation window saw unready:analysis." \
                "Last observed lifecycle status: ${observed_status:-unavailable}"
            rm -f -- "$interpreter_unavailability_marker" || fail \
                'Cannot release the fixture interpreter after observing unready:analysis.'
        fi

        if ! fixture_status="$(run_bounded 10m docker wait "$fixture_container")"; then
            fail \
                "Cannot complete provider check: the peer terminal status was not observed within 10 minutes." \
                'Cleanup will be attempted.'
        fi
        [[ "$fixture_status" == 0 ]] ||
            fail "provider check peer exited with status $fixture_status"

        # Normal shutdown must let the provider close its runner ownership.
        # The runner supervisor then reports the already-defined owner-loss
        # status instead of becoming an unobserved orphan.
        compose_provider_check 11m stop provider
        if ! provider_status="$(run_bounded 30s docker wait "$provider_container")"; then
            fail \
                'Cannot complete provider check: the provider stop command completed, but its terminal status was not observed within 30 seconds.' \
                'Cleanup will be attempted.'
        fi
        [[ "$provider_status" == 0 ]] ||
            fail "provider process exited with status $provider_status"
        if ! runner_status="$(run_bounded 45s docker wait "$runner_container")"; then
            fail \
                'Cannot complete provider check: the provider exited successfully, but the runner owner-loss terminal status was not observed within 45 seconds.' \
                'Cleanup will be attempted.'
        fi
        [[ "$runner_status" == 72 ]] ||
            fail "runner did not classify provider owner loss: status $runner_status"

        check_assertions_passed=1
        compose_provider_check 11m down --volumes --remove-orphans ||
            exit_external_failure "$?" \
                'Cannot complete provider check: runtime assertions passed, but removing the disposable check project did not complete successfully.' \
                'If removal was not interrupted, cleanup will be attempted once more.'
        # No container can retain the fixture after successful project removal;
        # transfer cleanup ownership away from the Docker-aware EXIT trap.
        provider_check_configured=0
        trap - EXIT
        fixture_cleanup_status=0
        rm -rf -- "$fixture_directory" || fixture_cleanup_status=$?
        (( fixture_cleanup_status == 0 )) ||
            exit_external_failure "$fixture_cleanup_status" \
                'Cannot complete provider check: runtime assertions passed and the disposable Docker project was removed, but host fixture-directory removal was not confirmed.' \
                "Inspect and remove the path if it remains after checking ownership: $fixture_directory"
        printf 'checked %s with %s\n' "$provider_image_ref" "$runner_image_ref"
        ;;
    config)
        compose_deployment 60s config
        ;;
    up)
        require_selected_checkout
        select_exact_stack_images
        require_owned_deployment_volumes
        require_owned_deployment_project up-safe
        compose_snapshot_directory="$(mktemp -d)"
        cleanup_deployment_snapshot() {
            # Cleanup must not replace the deployment failure that triggered
            # the EXIT trap; an undeleted path is reported as a warning.
            local status=$?
            trap - EXIT
            if ! rm -rf -- "$compose_snapshot_directory"; then
                printf 'Warning: could not remove deployment composition snapshot %s.\n' \
                    "$compose_snapshot_directory" >&2
            fi
            return "$status"
        }
        trap cleanup_deployment_snapshot EXIT
        chmod 0700 "$compose_snapshot_directory"
        compose_snapshot="$compose_snapshot_directory/compose.yml"
        : > "$compose_snapshot"
        chmod 0600 "$compose_snapshot"
        # Freeze one fully merged plan before any effect. Exact image IDs and
        # runtime policy then stay coherent through a potentially long stop;
        # mounted operator-file contents remain live and are revalidated below.
        compose_deployment 60s config > "$compose_snapshot" ||
            exit_external_failure "$?" \
                'Cannot begin provider replacement: rendering the selected deployment composition did not complete successfully. No existing provider was stopped.'
        [[ -s "$compose_snapshot" && -f "$compose_snapshot" && \
            ! -L "$compose_snapshot" ]] ||
            fail 'Cannot begin provider replacement: Compose produced no regular deployment composition. No existing provider was stopped.'
        chmod 0400 "$compose_snapshot"
        deployment_compose_snapshot="$compose_snapshot"
        # Rendering reads every source overlay. Recheck afterward so an
        # operator checkout change fails before validation or runtime effects;
        # subsequent Compose calls read only the captured plan.
        require_selected_checkout
        # Exercise the replacement image's mounted-file parsers and constructors
        # from the exact image selected above. Mounted operator inputs remain
        # live; the replacement process validates them again at startup.
        compose_deployment 60s run --rm --no-deps --no-TTY provider \
            validate-startup /run/config/magnet-provider/provider.toml \
            --maximum-shutdown-drain-seconds \
            "$provider_maximum_shutdown_drain_seconds" ||
            exit_external_failure "$?" \
                'Cannot begin provider replacement: startup validation with the selected provider image did not complete successfully. No existing provider was stopped.'
        compose_deployment 11m stop provider ||
            exit_external_failure "$?" \
                'Cannot continue provider replacement: stopping the current provider did not complete successfully, so its final state is uncertain.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
        # Compose preserves an already-running exact runner and replaces only a
        # missing, stopped, or drifted one. Provider startup then cannot mutate
        # that dependency because it runs with --no-deps.
        compose_deployment 2m up -d --wait \
            --wait-timeout "$runner_startup_wait_seconds" \
            --no-deps --no-build --pull never --remove-orphans runner ||
            exit_external_failure "$?" \
                'Cannot continue provider replacement: the stop step completed, but running state was not confirmed for the selected runner.' \
                'Runner replacement may be partial.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
        require_running_service_image \
            runner "$runner_compose_image_ref" \
            'Runner reconciliation reported success after the stop step; provider startup was not attempted.'
        compose_deployment 3m up -d --wait \
            --wait-timeout "$provider_startup_wait_seconds" \
            --no-deps --no-build --pull never --remove-orphans \
            --force-recreate provider || {
            provider_startup_status=$?
            # Preserve bounded evidence before a retry replaces it, but never
            # make SIGINT/SIGTERM wait through two new observation deadlines.
            if ! is_cancellation_status "$provider_startup_status"; then
                provider_startup_evidence_cancellation='Provider startup evidence collection was interrupted; the provider state remains uncertain.'
                compose_deployment 60s ps -a >&2 ||
                    preserve_diagnostic_cancellation "$?" \
                        "$provider_startup_evidence_cancellation" \
                        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
                compose_deployment 60s logs --no-color --tail 80 provider >&2 ||
                    preserve_diagnostic_cancellation "$?" \
                        "$provider_startup_evidence_cancellation" \
                        "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
            fi
            exit_external_failure "$provider_startup_status" \
                'Cannot complete provider replacement: the runner was reconciled and its exact image verified, but provider startup did not complete successfully.' \
                "The provider's current state is uncertain." \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
        }
        require_running_service_image \
            provider "$provider_compose_image_ref" \
            'The exact runner was verified before provider startup, which reported success, so the deployment may already be active.'
        cleanup_deployment_snapshot
        printf 'provider deployment ready: provider=%s runner=%s\n' \
            "$provider_compose_image_ref" "$runner_compose_image_ref"
        ;;
    status)
        deployment_status
        ;;
    provider-logs|runner-logs)
        deployment_logs "$log_service"
        ;;
    down)
        require_owned_deployment_project teardown-owned
        compose_teardown 11m \
            stop --timeout "$provider_stop_grace_seconds" provider ||
            exit_external_failure "$?" \
                'Cannot begin provider teardown: the provider stop operation did not complete successfully within its drain fence, so terminal-delivery state is uncertain.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
        compose_teardown 11m \
            down --timeout "$provider_stop_grace_seconds" --remove-orphans ||
            exit_external_failure "$?" \
                'Cannot complete provider teardown: removing the deployment did not complete successfully, so container state and the preserved private terminal-delivery record are uncertain.' \
                "Inspect with: make provider/deployment/status DEPLOYMENT=$deployment"
        ;;
esac
